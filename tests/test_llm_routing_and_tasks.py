from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator, ValidationError

for module_name in (
    "astrbot.core",
    "astrbot.core.agent",
    "astrbot.core.agent.run_context",
    "astrbot.core.agent.tool",
    "astrbot.core.astr_agent_context",
):
    sys.modules.setdefault(module_name, types.ModuleType(module_name))


class _FunctionTool:
    @classmethod
    def __class_getitem__(cls, item):
        return cls

    def __init__(self, *args, **kwargs):
        return None


sys.modules["astrbot.core.agent.run_context"].ContextWrapper = type(
    "ContextWrapper", (), {}
)
sys.modules["astrbot.core.agent.tool"].FunctionTool = _FunctionTool
sys.modules["astrbot.core.agent.tool"].ToolExecResult = type("ToolExecResult", (), {})
sys.modules["astrbot.core.astr_agent_context"].AstrAgentContext = type(
    "AstrAgentContext", (), {}
)

from tl.background_tasks import BackgroundTaskManager  # noqa: E402
from tl.core.models import Job  # noqa: E402
from tl.core.requests import GenerationRequest  # noqa: E402
from tl.core.states import JobState  # noqa: E402
from tl.llm_output import (  # noqa: E402
    image_locations,
    sanitize_task_result,
    sanitize_text,
)
from tl.llm_query_tools import GeminiImageLookupTool  # noqa: E402
from tl.llm_tools import (  # noqa: E402
    _build_batch_tool_parameters,
    _build_tool_parameters,
    _first_provider_candidate,
    _is_custom_size_tool_mode,
    _resolve_tool_size_params,
)
from tl.plugin_config import ProviderCandidate  # noqa: E402
from tl.provider_settings import provider_tool_profile  # noqa: E402
from tl.v2_tool_delivery import NativeToolBatchDelivery  # noqa: E402


def _context(event):
    return SimpleNamespace(context=SimpleNamespace(event=event))


class _Event:
    unified_msg_origin = "platform:friend:user-1"

    def __init__(self) -> None:
        self.sent: list[object] = []

    def plain_result(self, text: str):
        return text

    async def send(self, value) -> None:
        self.sent.append(value)


class _MessageSender:
    async def send(self, *args, **kwargs):
        return None


class _AvatarManager:
    async def fetch(self, *args, **kwargs):
        return None


@pytest.mark.asyncio
async def test_task_status_tool_enforces_session_ownership(tmp_path) -> None:
    manager = BackgroundTaskManager(tmp_path)
    record = await manager.create(
        session_id="platform:friend:user-1",
        kind="single",
        routing_mode="full_polling",
        message="running",
    )
    tool = GeminiImageLookupTool(
        plugin=SimpleNamespace(background_task_manager=manager)
    )

    owned = json.loads(
        await tool.call(_context(_Event()), kind="tasks", query=record["task_id"])
    )
    foreign_event = _Event()
    foreign_event.unified_msg_origin = "platform:friend:user-2"
    foreign = json.loads(
        await tool.call(_context(foreign_event), kind="tasks", query=record["task_id"])
    )

    assert owned["task_id"] == record["task_id"]
    assert "session_id" not in owned
    assert foreign == {"error": "任务不存在或不属于当前会话"}


@pytest.mark.asyncio
async def test_batch_cancellation_marks_record_interrupted(tmp_path) -> None:
    manager = BackgroundTaskManager(tmp_path)
    event = _Event()
    plugin = SimpleNamespace(
        background_task_manager=manager,
        message_sender=_MessageSender(),
        image_generator=SimpleNamespace(total_timeout=120),
    )
    record = await manager.create(
        session_id=event.unified_msg_origin,
        kind="batch",
        routing_mode="provider_retry",
        message="running",
    )
    delivery = NativeToolBatchDelivery(plugin, event)
    delivery.bind_record(record["task_id"])
    parent = Job(
        job_id="job-batch-1",
        request=GenerationRequest(prompt="draw", source="llm_batch", image_count=2),
        state=JobState.CANCELLED,
    )

    await delivery.deliver_failure(parent)

    result = await manager.get(record["task_id"], event.unified_msg_origin)
    assert result is not None
    assert result["status"] == "interrupted"
    assert result["message"] == "批量生成已取消"
    assert result["current_item"] is None
    # 取消不是生成失败：不唤醒 Agent，也不报告失败。
    assert event.sent == []


def test_message_sender_prepare_text_content_strips_inline_data_images(monkeypatch):
    components = sys.modules.get("astrbot.api.message_components")
    if components is None:
        components = types.ModuleType("astrbot.api.message_components")
        monkeypatch.setitem(sys.modules, "astrbot.api.message_components", components)
    for name in ("Image", "Node", "Plain"):
        if not hasattr(components, name):
            monkeypatch.setattr(components, name, type(name, (), {}), raising=False)

    tl_utils_stub = sys.modules.get("tl.tl_utils")
    if tl_utils_stub is not None:
        monkeypatch.setattr(
            tl_utils_stub, "file_uri_to_path", lambda _: None, raising=False
        )
        monkeypatch.setattr(
            tl_utils_stub, "is_valid_base64_image_str", lambda _: False, raising=False
        )

    from tl.message_sender import MessageSender

    sender = object.__new__(MessageSender)
    data_uri = "data:image/png;base64,iVBORw0KGgo="
    assert sender.prepare_text_content(data_uri) == ""
    assert sender.prepare_text_content(f"结果：{data_uri}完成") == "结果：完成"

    unpadded_data_uri = "data:image/png;base64,QUJD"
    folded_data_uri = "data:image/png;base64,iVBOR\r\nw0KGgo="
    assert sender.prepare_text_content(f"{unpadded_data_uri} Done") == "Done"
    assert sender.prepare_text_content(f"[{folded_data_uri}]") == ""
    assert (
        sender.prepare_text_content(f"- 前项\n\n{folded_data_uri}\n\n- 后项")
        == "- 前项\n\n- 后项"
    )


def test_image_locations_prefers_paths_and_keeps_public_urls(tmp_path: Path) -> None:
    local = tmp_path / "image.png"
    local.write_bytes(b"png")

    paths, urls = image_locations(
        [
            "https://public.example/image.png",
            "https://private.example/image.png?token=secret",
            "data:image/png;base64,iVBORw0KGgo=",
        ],
        [str(local)],
    )

    assert paths == [str(local)]
    assert urls == ["https://public.example/image.png"]


def test_sanitize_text_and_task_result_keep_only_safe_locations(
    tmp_path: Path,
) -> None:
    cleaned = sanitize_text("data:image/png;base64,iVBORw0KGgo= and normal text")
    assert "data:image" not in cleaned
    assert "normal text" in cleaned

    local = tmp_path / "image.png"
    local.write_bytes(b"png")
    result = sanitize_task_result(
        {
            "image_paths": [str(local)],
            "image_urls": [
                "https://public.example/image.png",
                "https://private.example/image.png?sig=secret",
            ],
            "text_content": "data:image/png;base64,iVBORw0KGgo=",
        }
    )

    assert result["image_paths"] == [str(local)]
    assert result["image_urls"] == ["https://public.example/image.png"]
    assert "data:image" not in result["text_content"]


def _plugin_with_candidates(*candidates):
    return SimpleNamespace(cfg=SimpleNamespace(provider_candidates=list(candidates)))


def _candidate(api_type: str, settings: dict | None = None):
    return SimpleNamespace(api_type=api_type, settings=settings or {})


def test_optional_options_schema_validates_nullable_types() -> None:
    candidates = [
        ProviderCandidate(id=api_type, api_type=api_type, settings={"model": model})
        for api_type, model in [
            ("openai_images", "gpt-image-1"),
            ("dashscope", "qwen-image-2.0"),
            ("minimax", "image-01"),
        ]
    ]
    plugin = _plugin_with_candidates(*candidates)
    single_schema = _build_tool_parameters(plugin)
    batch_schema = _build_batch_tool_parameters(plugin)
    Draft202012Validator.check_schema(single_schema)
    Draft202012Validator.check_schema(batch_schema)
    single_validator = Draft202012Validator(single_schema)
    batch_validator = Draft202012Validator(batch_schema)

    cases = [
        ({}, True),
        (
            {
                "quality": "high",
                "negative_prompt": "noise",
                "watermark": True,
                "output_format": "webp",
            },
            True,
        ),
        (
            {
                "quality": "",
                "negative_prompt": "",
                "watermark": False,
                "output_format": "",
            },
            True,
        ),
        (
            {
                "quality": None,
                "negative_prompt": None,
                "watermark": None,
                "output_format": None,
            },
            True,
        ),
        ({"quality": True}, False),
        ({"quality": 1}, False),
        ({"output_format": True}, False),
        ({"negative_prompt": False}, False),
        ({"watermark": "false"}, False),
        ({"watermark": 0}, False),
    ]
    for options, valid in cases:
        for validator, payload in (
            (single_validator, {"prompt": "draw", "options": options}),
            (
                batch_validator,
                {
                    "tasks": [{"name": "one", "prompt": "draw", "image_count": 1}],
                    "options": options,
                },
            ),
            (
                batch_validator,
                {
                    "tasks": [
                        {
                            "name": "one",
                            "prompt": "draw",
                            "image_count": 1,
                            "options": options,
                        }
                    ]
                },
            ),
        ):
            if valid:
                validator.validate(payload)
            else:
                with pytest.raises(ValidationError):
                    validator.validate(payload)


def test_tool_provider_mode_and_size_resolution() -> None:
    plugin = _plugin_with_candidates(
        _candidate("google", {"resolution": "2K"}),
        _candidate(
            "openai_images",
            {"size_mode": "custom", "custom_size": "1536x1024"},
        ),
    )
    assert _is_custom_size_tool_mode(plugin) is False
    params = _build_tool_parameters(plugin)
    assert "size" not in params["properties"]
    assert {"resolution", "aspect_ratio"} <= set(params["properties"])

    profile = provider_tool_profile(plugin, "openai_images")
    assert profile["active"] is True
    assert profile["custom_size_mode"] is True
    assert profile["settings"]["custom_size"] == "1536x1024"

    first = _candidate(
        "openai_images",
        {"size_mode": "custom", "custom_size": "1536x1024"},
    )
    custom_plugin = _plugin_with_candidates(first, _candidate("google"))
    assert _first_provider_candidate(custom_plugin) is first
    assert _first_provider_candidate(custom_plugin, provider="missing") is None
    assert _first_provider_candidate(custom_plugin, model="missing") is None
    assert _resolve_tool_size_params(custom_plugin, provider="missing") == (
        None,
        None,
        None,
    )
    assert _resolve_tool_size_params(custom_plugin) == ("1536x1024", None, None)
    assert _resolve_tool_size_params(
        custom_plugin, resolution="2K", aspect_ratio="16:9"
    ) == ("2K", "16:9", None)
