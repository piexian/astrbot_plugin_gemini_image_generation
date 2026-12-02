from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from packaging.version import Version

from tl import astrbot_compat, background_notify

_UMO = "test:FriendMessage:user"


@pytest.fixture(autouse=True)
def enabled_session_services(monkeypatch):
    monkeypatch.setattr(astrbot_compat, "ASTRBOT_VERSION", Version("4.29.4"))
    monkeypatch.setattr(
        background_notify,
        "SessionServiceManager",
        SimpleNamespace(
            is_session_enabled=AsyncMock(return_value=True),
            is_llm_enabled_for_session=AsyncMock(return_value=True),
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("pause_after_send", [False, True])
async def test_notify_keeps_astrbot_429_fallback(monkeypatch, pause_after_send):
    class LegacySession:
        @classmethod
        def from_str(cls, umo):
            return SimpleNamespace(message_type="friend")

    class LegacyCronEvent:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)
            self._has_send_oper = False

    class LegacyRequest:
        def __init__(self):
            self.conversation = None
            self.contexts = []
            self.system_prompt = ""
            self.prompt = ""
            self.func_tool = None

    class LegacyToolSet:
        def __init__(self):
            self.tools = []

        def add_tool(self, tool):
            self.tools = [t for t in self.tools if t.name != tool.name]
            self.tools.append(tool)

        def get_tool(self, name):
            return next((t for t in self.tools if t.name == name), None)

    class LegacyRunner:
        max_steps = None
        steps = 0

        async def step_until_done(self, max_steps):
            self.max_steps = max_steps
            self.steps += 1
            yield None
            cron_event = build.await_args.kwargs["event"]
            cron_event._has_send_oper = True
            if pause_after_send:
                manager = background_notify.SessionServiceManager
                manager.is_session_enabled.return_value = False
            self.steps += 1
            yield None
            self.steps += 1
            yield None

    runner = LegacyRunner()
    build = AsyncMock(return_value=SimpleNamespace(agent_runner=runner))
    get_conv = AsyncMock(
        return_value=SimpleNamespace(
            history='[{"role": "user", "content": "previous"}]'
        )
    )
    persist = AsyncMock()
    bump = AsyncMock()
    provider_settings = {"stream": True}
    builtin_send = SimpleNamespace(
        name="send_message_to_user", handler=None, call=AsyncMock()
    )
    context = SimpleNamespace(
        conversation_manager=object(),
        get_config=lambda umo: {
            "provider_settings": provider_settings,
            "agent_runner": {"config": {"misc": {"max_steps": 7}}},
        },
        get_llm_tool_manager=lambda: SimpleNamespace(
            get_builtin_tool=lambda tool_type: builtin_send
        ),
    )
    event = SimpleNamespace(unified_msg_origin="test:FriendMessage:user", role="member")
    plugin = SimpleNamespace(context=context)
    task_result = {"task_id": "task-429", "result": "完成"}

    monkeypatch.setattr(background_notify, "_OFFICIAL_API_READY", True)
    monkeypatch.setattr(background_notify, "ToolSet", LegacyToolSet)
    monkeypatch.setattr(
        background_notify,
        "MainAgentBuildConfig",
        lambda **kwargs: SimpleNamespace(**kwargs),
    )
    monkeypatch.setattr(background_notify, "_get_session_conv", get_conv)
    monkeypatch.setattr(background_notify, "build_main_agent", build)
    monkeypatch.setattr(
        background_notify,
        "BACKGROUND_TASK_RESULT_WOKE_SYSTEM_PROMPT",
        "Result: {background_task_result}",
    )
    monkeypatch.setattr(background_notify, "CronMessageEvent", LegacyCronEvent)
    monkeypatch.setattr(background_notify, "MessageSession", LegacySession)
    monkeypatch.setattr(background_notify, "ProviderRequest", LegacyRequest)
    monkeypatch.setattr(background_notify, "SendMessageToUserTool", object())
    monkeypatch.setattr(background_notify, "persist_agent_history", persist)
    monkeypatch.setattr(
        background_notify, "get_session_tool_timeout", lambda context, umo: 15
    )
    monkeypatch.setattr(background_notify, "_bump_delivery_count", bump)

    delivered = await background_notify.notify_llm_background_result(
        plugin,
        event,
        task_result,
        notice="旧版通知",
        scene="test-429",
        require_send_tool=False,
    )

    assert delivered is True
    build.assert_awaited_once()
    kwargs = build.await_args.kwargs
    cron_event = kwargs["event"]
    req = kwargs["req"]
    assert cron_event.role == "member"
    assert kwargs["config"].tool_call_timeout == 15
    assert kwargs["config"].streaming_response is True
    assert kwargs["config"].provider_settings is provider_settings
    assert req.contexts == [{"role": "user", "content": "previous"}]
    assert "task-429" in req.system_prompt
    assert req.prompt == background_notify._BACKGROUND_DELIVERY_PROMPT
    assert len(req.func_tool.tools) == 1
    assert req.func_tool.tools[0].name == "send_message_to_user"
    assert req.func_tool.tools[0] is not builtin_send
    assert req.func_tool.tools[0].call is not builtin_send.call
    assert runner.max_steps == 7
    assert runner.steps == (2 if pause_after_send else 3)
    persist.assert_awaited_once_with(
        context.conversation_manager,
        event=cron_event,
        req=req,
        summary_note="[BackgroundTask] 旧版通知",
    )
    bump.assert_awaited_once_with(plugin, task_result, scene="test-429")


def _image_msg(*, url="", file=""):
    return SimpleNamespace(chain=[SimpleNamespace(type="Image", url=url, file=file)])


def test_image_receipt_matches_sanitized_urls_and_requires_full_batch():
    result = {
        "items": [
            {"image_urls": ["HTTP://images.example.invalid/a.png?#preview"]},
            {
                "image_urls": [
                    "https://images.example.invalid/b.png?variant=a%2Fb&empty=#preview"
                ]
            },
        ]
    }
    sanitized_items = background_notify.sanitize_task_result(result)["items"]
    first_url = sanitized_items[0]["image_urls"][0]
    second_url = sanitized_items[1]["image_urls"][0]

    receipt = background_notify._ImageDeliveryReceipt(result)
    receipt.record(_image_msg(url="https://images.example.invalid/other.png"))
    receipt.record(_image_msg(url=first_url))
    receipt.record(_image_msg(url=first_url))
    assert receipt.complete is False

    receipt.record(_image_msg(url=second_url))
    assert receipt.complete is True


def test_image_receipt_rejects_query_mismatch_and_unmatchable_items():
    query_receipt = background_notify._ImageDeliveryReceipt(
        {"image_urls": ["https://images.example.invalid/gen.png?variant=a%2Fb"]}
    )
    query_receipt.record(
        _image_msg(url="https://images.example.invalid/gen.png?variant=a/b")
    )
    assert query_receipt.complete is False

    valid_url = "https://images.example.invalid/first.png"
    for blocked in (
        "HTTP://images.example.invalid/auth.png?token=synthetic-only",
        "https:///hostless.png",
        "DATA:image/png;base64,aGVsbG8=",
    ):
        receipt = background_notify._ImageDeliveryReceipt(
            {"items": [{"image_urls": [valid_url]}, {"image_urls": [blocked]}]}
        )
        assert len(receipt.expected) == 2
        receipt.record(_image_msg(url=valid_url))
        assert receipt.complete is False


@pytest.mark.asyncio
async def test_background_send_context_records_receipt_for_current_session_only():
    valid_url = "https://images.example.invalid/generated.png"
    receipt = background_notify._ImageDeliveryReceipt({"image_urls": [valid_url]})
    source = SimpleNamespace(unified_msg_origin=_UMO, is_stopped=lambda: False)
    send_results = iter([True, False, True])

    async def mutating_send(_session, message):
        for part in message.chain:
            part.file = "base64://mutated"
            part.url = "https://cdn.example.invalid/uploaded.png"
        return next(send_results)

    core = SimpleNamespace(send_message=AsyncMock(side_effect=mutating_send))
    boundary = background_notify._BackgroundSendContext(core, source, receipt)

    assert (
        await boundary.send_message(
            "test:FriendMessage:other", _image_msg(file=valid_url)
        )
        is True
    )
    assert receipt.complete is False

    assert await boundary.send_message(_UMO, _image_msg(file=valid_url)) is False
    assert receipt.complete is False

    assert await boundary.send_message(_UMO, _image_msg(file=valid_url)) is True
    assert receipt.complete is True
