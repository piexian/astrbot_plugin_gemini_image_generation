"""验证普通命令与原生后台记录读取的停止信号。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tl import background_notify
from tl.core.states import JobState

_UMO = "synthetic:FriendMessage:requester"


@pytest.mark.parametrize("kind", ["agent", "signal"])
def test_event_stopped_reads_agent_and_shared_signal(kind):
    signal = asyncio.Event()
    extras = {
        "agent_stop_requested": kind == "agent",
        "_background_stop_signal": signal,
    }
    if kind == "signal":
        signal.set()
    source = SimpleNamespace(is_stopped=lambda: False, get_extra=extras.get)

    assert background_notify._event_stopped(source)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("snapshot", "should_cancel"),
    [
        (SimpleNamespace(state=JobState.RUNNING), True),
        (SimpleNamespace(state=JobState.RESULT_READY), False),
        (None, False),
    ],
)
async def test_wait_foreground_job_cancels_only_before_result_ready(
    monkeypatch, snapshot, should_cancel
):
    signal = asyncio.Event()
    extras = {"_background_stop_signal": signal}
    source = SimpleNamespace(
        unified_msg_origin=_UMO,
        is_stopped=lambda: False,
        get_extra=extras.get,
    )
    monkeypatch.setattr(
        background_notify,
        "active_event_registry",
        SimpleNamespace(get_background_stop_signal=lambda _event: signal),
    )
    started = asyncio.Event()

    async def wait(_job_id, timeout=None):
        started.set()
        await asyncio.Event().wait()

    service = SimpleNamespace(
        wait=wait,
        get_status=AsyncMock(return_value=snapshot),
        cancel=AsyncMock(),
    )
    pending = asyncio.create_task(
        background_notify.wait_foreground_job(source, service, "fg-job")
    )
    await asyncio.wait_for(started.wait(), timeout=1)
    signal.set()

    with pytest.raises(background_notify.ForegroundStopped):
        await pending

    if should_cancel:
        service.cancel.assert_awaited_once_with("fg-job")
    else:
        service.cancel.assert_not_awaited()
