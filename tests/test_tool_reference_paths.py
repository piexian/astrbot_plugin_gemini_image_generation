"""reference_image_paths 参数与 tool_path_guard 的单元测试。"""

from __future__ import annotations

import asyncio
import base64
import importlib
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, call

import pytest

import tl.tool_path_guard as path_guard
from tl.background_tasks import BackgroundTaskManager
from tl.core.results import GenerationResult
from tl.core.states import JobState
from tl.image_generator import ImageGenerator
from tl.tool_path_guard import (
    expand_allowed_dirs,
    filter_reference_paths,
    is_path_allowed,
    is_supported_image_file,
    normalize_candidate,
    raw_has_traversal,
)

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/"
    "iZk9HQAAAABJRU5ErkJggg=="
)

# ---------- raw_has_traversal ----------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("a/b.png", False),
        ("a..b.png", False),
        ("../etc/passwd", True),
        ("a/../b", True),
        ("foo/../../etc", True),
        ("foo/%2e%2e/etc", True),
        ("a//b", False),
        ("/foo/bar", False),
        ("", False),
    ],
)
def test_raw_has_traversal_posix(raw, expected):
    assert raw_has_traversal(raw) is expected


def test_raw_has_traversal_windows_style():
    # backslash 会被统一为 / 处理
    assert raw_has_traversal("a\\..\\b") is True
    assert raw_has_traversal("..\\passwd") is True
    assert raw_has_traversal("a\\b\\c.png") is False


# ---------- normalize_candidate ----------


def test_normalize_candidate_strips_quotes(tmp_path):
    f = tmp_path / "x.png"
    f.write_bytes(PNG_1X1)
    p = normalize_candidate(f'"{f}"')
    assert p is not None and p == f.resolve()


def test_normalize_candidate_empty():
    assert normalize_candidate("") is None
    assert normalize_candidate("   ") is None


def test_normalize_candidate_expanduser(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    p = normalize_candidate("~/sub/a.png")
    assert p is not None
    assert str(tmp_path) in str(p)


def test_normalize_candidate_file_uri(tmp_path):
    f = tmp_path / "x.png"
    f.write_bytes(PNG_1X1)
    p = normalize_candidate(f.resolve().as_uri())
    assert p is not None and p == f.resolve()


# ---------- is_path_allowed ----------


def test_is_path_allowed_inside(tmp_path):
    sub = tmp_path / "tool_images"
    sub.mkdir()
    allowed = expand_allowed_dirs([str(tmp_path)])
    f = sub / "a.png"
    f.write_bytes(b"data")
    assert is_path_allowed(f.resolve(), allowed) is True


def test_is_path_allowed_outside(tmp_path):
    allowed = expand_allowed_dirs([str(tmp_path)])
    # /etc/passwd 通常存在但不属于 tmp_path
    etc = Path("/etc/passwd")
    if etc.exists():
        assert is_path_allowed(etc.resolve(), allowed) is False


def test_is_path_allowed_rejects_sibling_prefix(tmp_path):
    sibling = tmp_path.parent / f"{tmp_path.name}-other"
    sibling.mkdir()
    f = sibling / "a.png"
    f.write_bytes(b"data")
    allowed = expand_allowed_dirs([str(tmp_path)])
    assert is_path_allowed(f.resolve(), allowed) is False


def test_is_path_allowed_empty_allowed(tmp_path):
    f = tmp_path / "a.png"
    f.write_bytes(b"data")
    assert is_path_allowed(f.resolve(), []) is False


# ---------- filter_reference_paths ----------


def _make_img(dir_path: Path, name: str = "a.png") -> Path:
    p = dir_path / name
    p.write_bytes(PNG_1X1)
    return p


def test_is_supported_image_file_rejects_broken_image(tmp_path):
    f = tmp_path / "broken.png"
    f.write_bytes(b"\x89PNG\r\n\x1a\n")
    assert is_supported_image_file(f) is False


def test_is_supported_image_file_rejects_non_image(tmp_path):
    f = tmp_path / "not-image.png"
    f.write_text("secret", encoding="utf-8")
    assert is_supported_image_file(f) is False


def test_is_supported_image_file_registers_heif_opener_when_available(
    monkeypatch,
    tmp_path,
):
    calls = []
    heif_module = types.ModuleType("pillow_heif")
    heif_module.register_heif_opener = lambda: calls.append("registered")
    monkeypatch.setitem(sys.modules, "pillow_heif", heif_module)
    f = _make_img(tmp_path)

    assert is_supported_image_file(f) is True
    assert calls == ["registered"]


def test_filter_whitelist_accepts_inside(tmp_path):
    f = _make_img(tmp_path)
    accepted, rejected = filter_reference_paths(
        [str(f)], allowed_dirs=[str(tmp_path)], global_mode=False
    )
    assert accepted == [f.resolve().as_uri()]
    assert rejected == []


def test_filter_whitelist_accepts_quoted_path_as_normalized_uri(tmp_path):
    f = _make_img(tmp_path)
    accepted, rejected = filter_reference_paths(
        [f'"{f}"'], allowed_dirs=[str(tmp_path)], global_mode=False
    )
    assert accepted == [f.resolve().as_uri()]
    assert rejected == []


def test_filter_whitelist_rejects_outside(tmp_path):
    # /etc/passwd 在白名单外
    etc = Path("/etc/passwd")
    if not etc.exists():
        pytest.skip("/etc/passwd 不存在，无法测试越界拒绝")
    accepted, rejected = filter_reference_paths(
        [str(etc)], allowed_dirs=[str(tmp_path)], global_mode=False
    )
    assert accepted == []
    assert len(rejected) == 1


def test_filter_whitelist_rejects_outside_before_image_validation(
    monkeypatch,
    tmp_path,
):
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    ref = _make_img(outside)

    def fail_if_called(path):
        raise AssertionError(f"不应打开白名单外文件: {path}")

    monkeypatch.setattr(path_guard, "is_supported_image_file", fail_if_called)

    accepted, rejected = path_guard.filter_reference_paths(
        [str(ref)], allowed_dirs=[str(allowed)], global_mode=False
    )

    assert accepted == []
    assert rejected == [str(ref)]


def test_filter_rejects_traversal_even_in_whitelist(tmp_path):
    # 含 .. 的路径即便最终落在白名单内也直接拒绝
    sub = tmp_path / "sub"
    sub.mkdir()
    _make_img(sub, "a.png")
    # 构造含 .. 的等价路径
    rel_with_dotdot = sub / ".." / "sub" / "a.png"
    accepted, rejected = filter_reference_paths(
        [str(rel_with_dotdot)], allowed_dirs=[str(tmp_path)], global_mode=False
    )
    assert accepted == []
    assert len(rejected) == 1


def test_filter_rejects_nonexistent(tmp_path):
    accepted, rejected = filter_reference_paths(
        [str(tmp_path / "noexist.png")],
        allowed_dirs=[str(tmp_path)],
        global_mode=False,
    )
    assert accepted == []
    assert len(rejected) == 1


def test_filter_rejects_non_image_even_in_global_mode(tmp_path):
    f = tmp_path / "not-image.png"
    f.write_text("secret", encoding="utf-8")
    accepted, rejected = filter_reference_paths(
        [str(f)], allowed_dirs=[], global_mode=True
    )
    assert accepted == []
    assert rejected == [str(f)]


def test_filter_global_mode_accepts_any_existing_image(tmp_path):
    f = _make_img(tmp_path)
    accepted, rejected = filter_reference_paths(
        [str(f)], allowed_dirs=[], global_mode=True
    )
    assert accepted == [f.resolve().as_uri()]
    assert rejected == []


def test_filter_global_mode_still_rejects_traversal(tmp_path):
    sub = tmp_path / "sub"
    sub.mkdir()
    _make_img(sub, "a.png")
    rel_with_dotdot = str(sub / ".." / "sub" / "a.png")
    accepted, rejected = filter_reference_paths(
        [rel_with_dotdot], allowed_dirs=[], global_mode=True
    )
    assert accepted == []
    assert len(rejected) == 1


def test_filter_global_mode_rejects_nonexistent():
    accepted, rejected = filter_reference_paths(
        ["/this/does/not/exist.png"], allowed_dirs=[], global_mode=True
    )
    assert accepted == []
    assert len(rejected) == 1


def test_filter_skips_non_string_and_empty(tmp_path):
    accepted, rejected = filter_reference_paths(
        ["", None, "   "],  # type: ignore[list-item]
        allowed_dirs=[str(tmp_path)],
        global_mode=False,
    )
    assert accepted == []
    assert len(rejected) == 3


def test_filter_rejects_non_iterable_raw_paths(tmp_path):
    accepted, rejected = filter_reference_paths(
        True,
        allowed_dirs=[str(tmp_path)],
        global_mode=False,
    )
    assert accepted == []
    assert rejected == ["True"]


def test_filter_rejects_mapping_raw_paths(tmp_path):
    accepted, rejected = filter_reference_paths(
        {"path": str(tmp_path / "a.png")},
        allowed_dirs=[str(tmp_path)],
        global_mode=False,
    )
    assert accepted == []
    assert len(rejected) == 1


def test_filter_rejects_mixed_non_string_items(tmp_path):
    f = _make_img(tmp_path)
    accepted, rejected = filter_reference_paths(
        [str(f), 123, False],
        allowed_dirs=[str(tmp_path)],
        global_mode=False,
    )
    assert accepted == [f.resolve().as_uri()]
    assert rejected == ["123", "False"]


def test_image_handler_keeps_file_uri_reference_images(monkeypatch):
    components_module = types.ModuleType("astrbot.api.message_components")
    components_module.At = type("At", (), {})
    components_module.Image = type("Image", (), {})
    components_module.Reply = type("Reply", (), {})
    monkeypatch.setitem(
        sys.modules, "astrbot.api.message_components", components_module
    )

    tl_utils_module = sys.modules["tl.tl_utils"]
    monkeypatch.setattr(
        tl_utils_module, "AvatarManager", type("AvatarManager", (), {}), raising=False
    )
    monkeypatch.setattr(
        tl_utils_module, "is_valid_base64_image_str", lambda value: False, raising=False
    )

    from tl.image_handler import ImageHandler

    image_handler = ImageHandler(log_debug_fn=lambda msg: None)
    file_uri = "file:///tmp/tool_images/ref.png"

    assert image_handler.filter_valid_reference_images([file_uri], "消息图片") == [
        file_uri
    ]


# ---------- expand_allowed_dirs ----------


def test_expand_default_dirs_always_present():
    # 默认目录即使不存在也保留
    resolved = expand_allowed_dirs(None)
    # ~/.astrbot/data 经 expanduser 后应存在
    home_data = Path("~/.astrbot/data").expanduser().resolve(strict=False)
    assert home_data in resolved


def test_expand_user_configured_must_exist(tmp_path):
    resolved = expand_allowed_dirs([str(tmp_path)])
    assert tmp_path.resolve() in resolved
    # 不存在的用户目录被跳过
    resolved2 = expand_allowed_dirs([str(tmp_path / "noexist")])
    assert tmp_path.resolve() not in resolved2


def test_expand_env_var(monkeypatch, tmp_path):
    monkeypatch.setenv("ASTRBOT_DATA_PATH", str(tmp_path))
    resolved = expand_allowed_dirs(None)
    assert tmp_path.resolve() in resolved


def test_expand_env_var_skipped_when_empty(monkeypatch):
    monkeypatch.setenv("ASTRBOT_DATA_PATH", "   ")
    # 不应抛错
    resolved = expand_allowed_dirs(None)
    assert isinstance(resolved, list)


# ---------- schema 集成 ----------


def test_tool_base_properties_has_references():
    import sys
    import types

    if "tl.llm_tools" not in sys.modules:
        for name in (
            "astrbot.core",
            "astrbot.core.agent",
            "astrbot.core.agent.run_context",
            "astrbot.core.agent.tool",
            "astrbot.core.astr_agent_context",
        ):
            if name not in sys.modules:
                sys.modules[name] = types.ModuleType(name)
        sys.modules["astrbot.core.agent.run_context"].ContextWrapper = type(
            "ContextWrapper", (), {}
        )
        sys.modules["astrbot.core.agent.tool"].FunctionTool = type(
            "FunctionTool", (), {"__class_getitem__": classmethod(lambda cls, it: cls)}
        )
        sys.modules["astrbot.core.agent.tool"].ToolExecResult = type(
            "ToolExecResult", (), {}
        )
        sys.modules["astrbot.core.astr_agent_context"].AstrAgentContext = type(
            "AstrAgentContext", (), {}
        )
        if "mcp" not in sys.modules:
            mcp_module = types.ModuleType("mcp")
            mcp_module.types = types.ModuleType("mcp.types")
            sys.modules["mcp"] = mcp_module
            sys.modules["mcp.types"] = mcp_module.types

    from tl.llm_tools import _build_tool_base_properties, _build_tool_description

    props = _build_tool_base_properties()
    assert "references" in props
    assert props["references"]["type"] == "array"
    guidance = props["references"]["description"] + _build_tool_description(None)
    assert (
        all(
            text in guidance
            for text in (
                "当前消息和被引用消息里的图片",
                "不读取聊天历史",
                "确实包含图片",
                "两者都没有图片",
                "不要传 current",
                "gen:last",
                "kind=history",
            )
        )
        and "引用的是纯文字消息" not in guidance
    )


# ---------- GeminiImageGenerationTool.call 集成 ----------


class _FakeV2Service:
    """轻量 v2 投影：只记录提交请求与参考图，不经过调度器。"""

    def __init__(self, generated_path: Path) -> None:
        self.generated_path = generated_path
        self.requests: list[Any] = []
        self.prepared_references: list[tuple[str, ...]] = []
        self.trusted_local: list[bool] = []
        self.closed = False

    async def prepare_references(self, references, *, requester, trusted_local=False):
        self.prepared_references.append(tuple(references))
        self.trusted_local.append(bool(trusted_local))
        return tuple(references)

    async def submit(self, request, *, admission=None, delivery=None):
        self.requests.append(request)
        return SimpleNamespace(job_id="job-fake-1", umo=request.requester.get("umo"))

    def result_wait_timeout(self, deadline_seconds):
        return deadline_seconds + 50

    def attach_delivery(self, job_id, delivery):
        return False

    async def wait(self, job_id, timeout=None):
        return SimpleNamespace(
            job_id=job_id,
            state=JobState.SUCCEEDED,
            result=GenerationResult(
                artifacts=(str(self.generated_path),),
                text=None,
                provider="legacy",
                model="auto",
                candidate_id="cand-1",
            ),
            error_code=None,
            error_message=None,
        )

    async def cancel(self, job_id):
        return None


class _FakePlugin:
    def __init__(
        self,
        *,
        allowed_dirs: list[str],
        generated_path: Path,
        event_refs: list[str] | None = None,
    ) -> None:
        self.cfg = SimpleNamespace(
            llm_tool_reference_path_mode="whitelist",
            llm_tool_reference_allowed_dirs=allowed_dirs,
            provider_candidates=[],
            reference_cross_session=False,
            preserve_reference_image_size=False,
        )
        self.api_client = object()
        self.avatar_handler = SimpleNamespace(
            download_user_avatar=AsyncMock(return_value="avatar-ref")
        )
        self.generated_path = generated_path
        self.v2_service = _FakeV2Service(generated_path)
        self.background_task_manager = BackgroundTaskManager(
            generated_path.parent / "records"
        )
        self.generation_tracker = SimpleNamespace(enabled=False)
        self.image_generator = ImageGenerator(
            context=None,
            api_client=object(),
            filter_valid_fn=lambda images, source: images or [],
        )
        self.image_handler = SimpleNamespace(
            fetch_images_from_event=AsyncMock(return_value=(event_refs or [], []))
        )

    def _ensure_v2_service(self):
        return self.v2_service


def _tool_context():
    event = SimpleNamespace(get_sender_id=lambda: "sender-1")
    return SimpleNamespace(context=SimpleNamespace(event=event))


@pytest.mark.asyncio
async def test_tool_call_accepts_references_and_ignores_legacy_keys(tmp_path):
    from tl.llm_tools import GeminiImageGenerationTool

    allowed = tmp_path / "allowed"
    allowed.mkdir()
    ref = _make_img(allowed, "ref.png")
    generated = _make_img(tmp_path, "generated.png")
    plugin = _FakePlugin(
        allowed_dirs=[str(allowed)],
        generated_path=generated,
        event_refs=["event-ref"],
    )

    result = await GeminiImageGenerationTool(plugin=plugin).call(
        _tool_context(),
        prompt="改成水彩风",
        references=[str(ref)],
        deliver="return",
        use_reference_images=False,
        include_user_avatar=True,
        reference_image_paths=["/ignored/legacy.png"],
        for_forum=True,
    )

    assert "图像生成完成" in result
    # 用户本地图经路径守卫放行后按 trusted_local 提交，头像引用被旧键忽略。
    (request,) = plugin.v2_service.requests
    assert request.reference_images == (ref.resolve().as_uri(),)
    assert plugin.v2_service.prepared_references == [(ref.resolve().as_uri(),)]
    assert plugin.v2_service.trusted_local == [True]


@pytest.mark.asyncio
async def test_tool_call_rejects_reference_before_admission(tmp_path):
    from tl.llm_tools import GeminiImageGenerationTool

    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    generated = _make_img(tmp_path, "generated.png")
    plugin = _FakePlugin(allowed_dirs=[str(allowed)], generated_path=generated)

    result = await GeminiImageGenerationTool(plugin=plugin).call(
        _tool_context(),
        prompt="改成水彩风",
        references=[str(outside / "ref.png")],
    )

    assert "参考图解析失败" in result
    # 参考图解析失败发生在提交之前：没有 v2 请求，也没有建 Job。
    assert plugin.v2_service.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("references", "event_refs", "avatar_result", "max_images", "expected"),
    [
        (["current"], [], "avatar-ref", 8, "当前消息没有图片"),
        (["avatar:sender"], [], None, 8, "头像获取失败"),
        (["current", "avatar:sender"], ["event-ref"], "avatar-ref", 1, "参考图共 2 张"),
    ],
)
async def test_tool_call_validates_reference_resolution_before_quota(
    tmp_path,
    references,
    event_refs,
    avatar_result,
    max_images,
    expected,
):
    from tl.llm_tools import GeminiImageGenerationTool

    plugin = _FakePlugin(
        allowed_dirs=[str(tmp_path)],
        generated_path=tmp_path / "unused.png",
        event_refs=event_refs,
    )
    plugin.image_generator = SimpleNamespace(
        max_reference_images=max_images, get_request_stats=lambda: {}
    )
    plugin.avatar_handler.download_user_avatar = AsyncMock(return_value=avatar_result)

    result = await GeminiImageGenerationTool(plugin=plugin).call(
        _tool_context(), prompt="draw", references=references
    )

    assert expected in result
    # 前置校验不通过时不提交请求，因此不经调度器扣任何额度。
    assert plugin.v2_service.requests == []


@pytest.mark.asyncio
async def test_batch_reference_fields_remain_legacy_until_batch_split(tmp_path):
    from tl.llm_tools import _prepare_batch_tasks

    plugin = _FakePlugin(
        allowed_dirs=[str(tmp_path)],
        generated_path=tmp_path / "unused.png",
        event_refs=["event-ref"],
    )
    plugin.cfg.batch_max_tasks = 1
    plugin.cfg.batch_max_images_per_task = 1
    plugin.image_generator = SimpleNamespace(
        max_reference_images=2, get_request_stats=lambda: {}
    )

    prepared, error = await _prepare_batch_tasks(
        plugin,
        _tool_context().context.event,
        [
            {
                "name": "draw",
                "prompt": "draw",
                "provider": "example",
                "image_count": 1,
                "use_reference_images": True,
            }
        ],
    )

    assert error is None
    assert prepared[0]["reference_images"] == ["event-ref"]


class _FakeQuoteImage:
    def __init__(self, url=None, file=None):
        self.url = url
        self.file = file


class _FakeQuoteReply:
    def __init__(self, id, chain=None):
        self.id = id
        self.chain = chain or []


class _FakeQuoteAt:
    pass


class _FakeQuoteEvent:
    def __init__(
        self,
        message,
        *,
        bot=None,
        platform="aiocqhttp",
        group_id="100",
        unified_msg_origin="session:a",
    ):
        self.message_obj = SimpleNamespace(
            message=message,
            self_id="bot-1",
            group_id=group_id,
            sender=SimpleNamespace(user_id="sender-1"),
        )
        self.bot = bot
        self.platform = platform
        self.unified_msg_origin = unified_msg_origin

    def get_messages(self):
        return self.message_obj.message

    def get_self_id(self):
        return self.message_obj.self_id

    def get_group_id(self):
        return self.message_obj.group_id

    def get_platform_name(self):
        return self.platform


class _FakeQuoteAPI:
    def __init__(self, fail_sources=()):
        self.fail_sources = set(fail_sources)
        self.calls = []

    async def _normalize_reference_image_input(self, source, *, image_input_mode):
        self.calls.append((source, image_input_mode))
        if source in self.fail_sources:
            raise ValueError("conversion failed")
        return source, f"converted:{source}"


def _quote_image_handler(monkeypatch, api_client):
    components_module = types.ModuleType("astrbot.api.message_components")
    components_module.Image = _FakeQuoteImage
    components_module.Reply = _FakeQuoteReply
    components_module.At = _FakeQuoteAt
    monkeypatch.setitem(
        sys.modules, "astrbot.api.message_components", components_module
    )

    tl_utils_module = types.ModuleType("tl.tl_utils")
    tl_utils_module.AvatarManager = type("AvatarManager", (), {})
    tl_utils_module.is_valid_base64_image_str = lambda value: False
    tl_utils_module.encode_file_to_base64 = AsyncMock()
    monkeypatch.setitem(sys.modules, "tl.tl_utils", tl_utils_module)

    monkeypatch.delitem(sys.modules, "tl.image_handler", raising=False)
    module = importlib.import_module("tl.image_handler")
    monkeypatch.setattr(module, "Image", _FakeQuoteImage)
    monkeypatch.setattr(module, "Reply", _FakeQuoteReply)
    monkeypatch.setattr(module, "At", _FakeQuoteAt)
    return module.ImageHandler(api_client=api_client, log_debug_fn=lambda msg: None)


@pytest.mark.asyncio
async def test_aiocqhttp_group_reply_get_msg_fallback(monkeypatch):
    current_url = "https://example.test/current.png"
    failed_url = "https://example.test/failed.png"
    api = _FakeQuoteAPI(fail_sources={failed_url})
    handler = _quote_image_handler(monkeypatch, api)
    call_action = AsyncMock(
        side_effect=[
            {
                "data": {
                    "message_type": "group",
                    "group_id": "100",
                    "message": [
                        {"type": "image", "data": {"url": current_url}},
                        {
                            "type": "image",
                            "data": {"url": failed_url, "file": "fallback.png"},
                        },
                    ],
                }
            },
            {},
        ]
    )
    bot = SimpleNamespace(api=SimpleNamespace(call_action=call_action))
    event = _FakeQuoteEvent(
        [_FakeQuoteImage(url=current_url), _FakeQuoteReply(id="42")], bot=bot
    )

    images, avatars = await handler.fetch_images_from_event(event)

    assert images == [f"converted:{current_url}", "converted:fallback.png"]
    assert avatars == []
    assert [source for source, _ in api.calls] == [
        current_url,
        failed_url,
        "fallback.png",
    ]
    assert call_action.await_args_list == [
        call("get_msg", message_id=42),
        call("get_image", file="fallback.png"),
    ]

    chain_url = "https://example.test/chain.png"
    chain_call_action = AsyncMock()
    chain_event = _FakeQuoteEvent(
        [_FakeQuoteReply(id="42", chain=[_FakeQuoteImage(url=chain_url)])],
        bot=SimpleNamespace(api=SimpleNamespace(call_action=chain_call_action)),
    )

    chain_images, _ = await handler.fetch_images_from_event(chain_event)

    assert chain_images == [f"converted:{chain_url}"]
    chain_call_action.assert_not_awaited()

    recovered_url = "https://example.test/recovered.png"
    bare_file = "napcat-image-id"

    async def recover_file(action, **kwargs):
        if action == "get_msg":
            return {
                "data": {
                    "message_type": "group",
                    "group_id": "100",
                    "message": [{"type": "image", "data": {"file": bare_file}}],
                }
            }
        if action == "get_image":
            return {"url": recovered_url}
        raise AssertionError(f"unexpected action: {action}")

    file_call_action = AsyncMock(side_effect=recover_file)
    file_event = _FakeQuoteEvent(
        [_FakeQuoteReply(id="43")],
        bot=SimpleNamespace(api=SimpleNamespace(call_action=file_call_action)),
    )

    file_images, _ = await handler.fetch_images_from_event(file_event)

    assert file_images == [f"converted:{recovered_url}"]
    assert file_call_action.await_args_list == [
        call("get_msg", message_id=43),
        call("get_image", file=bare_file),
    ]
    assert bare_file not in [source for source, _ in api.calls]


@pytest.mark.asyncio
async def test_aiocqhttp_private_reply_cq_image_and_platform_guard(monkeypatch):
    api = _FakeQuoteAPI()
    handler = _quote_image_handler(monkeypatch, api)
    response = {
        "message_type": "private",
        "raw_message": (
            "[CQ:image,url=https://example.test/a.png?x=1&amp;y=2,file=fallback.png]"
        ),
    }
    call_action = AsyncMock(return_value=response)
    event = _FakeQuoteEvent(
        [_FakeQuoteReply(id="abc")],
        bot=SimpleNamespace(call_action=call_action),
        group_id=None,
    )

    images, _ = await handler.fetch_images_from_event(event)

    unescaped_url = "https://example.test/a.png?x=1&y=2"
    assert images == [f"converted:{unescaped_url}"]
    assert api.calls == [(unescaped_url, "force_base64")]
    call_action.assert_awaited_once_with("get_msg", message_id="abc")

    negative_call_action = AsyncMock(return_value=response)
    negative_event = _FakeQuoteEvent(
        [_FakeQuoteReply(id="-12345")],
        bot=SimpleNamespace(call_action=negative_call_action),
        group_id=None,
    )

    negative_images, _ = await handler.fetch_images_from_event(negative_event)

    assert negative_images == [f"converted:{unescaped_url}"]
    negative_call_action.assert_awaited_once_with("get_msg", message_id=-12345)

    webchat_call_action = AsyncMock(return_value=response)
    webchat_event = _FakeQuoteEvent(
        [_FakeQuoteReply(id="abc")],
        bot=SimpleNamespace(call_action=webchat_call_action),
        platform="webchat",
        group_id=None,
    )

    assert await handler.fetch_images_from_event(webchat_event) == ([], [])
    webchat_call_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_reply_get_msg_safety_and_cancellation(monkeypatch):
    handler = _quote_image_handler(monkeypatch, _FakeQuoteAPI())
    scenarios = [
        SimpleNamespace(
            api=SimpleNamespace(
                call_action=AsyncMock(side_effect=asyncio.TimeoutError())
            )
        ),
        SimpleNamespace(),
        SimpleNamespace(
            api=SimpleNamespace(
                call_action=AsyncMock(
                    return_value={
                        "data": {
                            "message_type": "group",
                            "group_id": "200",
                            "message": [
                                {
                                    "type": "image",
                                    "data": {"url": "https://example.test/other.png"},
                                }
                            ],
                        }
                    }
                )
            )
        ),
        SimpleNamespace(
            api=SimpleNamespace(
                call_action=AsyncMock(
                    return_value={
                        "data": {
                            "message_type": "group",
                            "group_id": "100",
                            "message": [{"type": "text", "data": {"text": "plain"}}],
                        }
                    }
                )
            )
        ),
    ]

    for bot in scenarios:
        event = _FakeQuoteEvent([_FakeQuoteReply(id="1")], bot=bot)
        assert await handler.fetch_images_from_event(event) == ([], [])

    private_call_action = AsyncMock(
        return_value={
            "data": {
                "message_type": "private",
                "user_id": "other-user",
                "sender": {"user_id": "other-user"},
                "message": [
                    {
                        "type": "image",
                        "data": {"url": "https://example.test/private.png"},
                    }
                ],
            }
        }
    )
    private_event = _FakeQuoteEvent(
        [_FakeQuoteReply(id="1")],
        bot=SimpleNamespace(api=SimpleNamespace(call_action=private_call_action)),
        group_id=None,
    )

    assert await handler.fetch_images_from_event(private_event) == ([], [])
    private_call_action.assert_awaited_once_with("get_msg", message_id=1)

    cancelling_event = _FakeQuoteEvent(
        [_FakeQuoteReply(id="1")],
        bot=SimpleNamespace(
            api=SimpleNamespace(
                call_action=AsyncMock(side_effect=asyncio.CancelledError())
            )
        ),
    )
    with pytest.raises(asyncio.CancelledError):
        await handler.fetch_images_from_event(cancelling_event)


@pytest.mark.asyncio
async def test_message_reference_miss_uses_real_handler_and_session_guard(
    monkeypatch,
):
    from tl.context_images import ContextImageStore
    from tl.internal_references import (
        InternalReferenceError,
        ReferenceResolver,
        parse_references,
    )

    api = _FakeQuoteAPI()
    handler = _quote_image_handler(monkeypatch, api)
    image_url = "https://example.test/message.png"
    other_url = "https://example.test/other-group.png"
    call_action = AsyncMock(
        side_effect=[
            {
                "data": {
                    "message_type": "group",
                    "group_id": "100",
                    "message": [
                        {"type": "image", "data": {"url": image_url}},
                    ],
                }
            },
            {
                "data": {
                    "message_type": "group",
                    "group_id": "200",
                    "message": [
                        {"type": "image", "data": {"url": other_url}},
                    ],
                }
            },
        ]
    )
    event = _FakeQuoteEvent(
        [], bot=SimpleNamespace(api=SimpleNamespace(call_action=call_action))
    )
    resolver = ReferenceResolver(
        image_handler=handler,
        avatar_handler=None,
        generation_tracker=SimpleNamespace(enabled=False),
        settings=lambda: {
            "cross_session": False,
            "history_enabled": False,
            "max_reference_images": 8,
            "allowed_dirs": [],
            "global_paths": False,
        },
        context_image_store=ContextImageStore(),
    )

    resolved = await resolver.resolve(parse_references(["msg:900"]), event)

    assert resolved.message_images == [f"converted:{image_url}"]
    assert resolved.gallery_files == []
    assert resolved.gallery_names == []

    with pytest.raises(InternalReferenceError) as caught:
        await resolver.resolve(parse_references(["msg:901"]), event)
    assert caught.value.code == "reference_resolve_failed"
    assert api.calls == [(image_url, "force_base64")]
    assert call_action.await_args_list == [
        call("get_msg", message_id=900),
        call("get_msg", message_id=901),
    ]

    file = "a" * 512
    no_call_action_event = _FakeQuoteEvent([], bot=SimpleNamespace())
    assert await handler.fetch_image_payload(no_call_action_event, file) is None
    converted = await handler.resolve_context_image(
        no_call_action_event, image_data={"file": file}
    )
    assert converted == f"converted:{file}"
