from __future__ import annotations

import json
import sys
import types
from types import SimpleNamespace

import pytest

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
from tl.llm_query_tools import GeminiImageLookupTool  # noqa: E402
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
