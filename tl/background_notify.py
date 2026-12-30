"""识别宿主停止信号，并在普通命令的前台等待期间保护已经落地的结果。"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

from astrbot.core.utils.active_event_registry import active_event_registry

from .core.errors import JobNotFoundError, StaleJobError
from .core.states import TERMINAL_STATES, JobState


class ForegroundStopped(Exception):
    """当前会话收到停止请求，前台等待已中止。"""


def _event_stopped(event: Any) -> bool:
    if event is None:
        return False
    get_extra = getattr(event, "get_extra", None)
    if callable(get_extra):
        try:
            if get_extra("agent_stop_requested") is True:
                return True
            signal: Any = get_extra("_background_stop_signal")
            if signal is not None and signal.is_set():
                return True
        except Exception:
            return True
    checker = getattr(event, "is_stopped", None)
    if checker is None:
        return False
    try:
        value = checker() if callable(checker) else checker
        return value is not False
    except Exception:
        return True


def _mark_event_stopped(event: Any) -> None:
    if event is None:
        return
    set_extra = getattr(event, "set_extra", None)
    if callable(set_extra):
        try:
            set_extra("agent_stop_requested", True)
        except Exception:
            pass
    get_extra = getattr(event, "get_extra", None)
    if callable(get_extra):
        try:
            signal: Any = get_extra("_background_stop_signal")
            if signal is not None:
                signal.set()
        except Exception:
            pass


async def cancel_unsettled_job(service: Any, job_id: str) -> bool:
    """取消尚未产出结果的前台 Job；结果已落地或任务不存在时保留收尾与历史记录。"""
    get_status = getattr(service, "get_status", None)
    if callable(get_status):
        try:
            status_awaitable: Any = get_status(job_id)
            snapshot = await asyncio.shield(status_awaitable)
        except Exception:
            return False
        if snapshot is None:
            return False
        state = getattr(snapshot, "state", None)
        if state in TERMINAL_STATES or state in {
            JobState.RESULT_READY,
            JobState.DELIVERY_PENDING,
        }:
            return False
    cancel = getattr(service, "cancel", None)
    if not callable(cancel):
        return False
    kwargs = (
        {"preserve_settled": True}
        if "preserve_settled" in inspect.signature(cancel).parameters
        else {}
    )
    try:
        cancel_awaitable: Any = cancel(job_id, **kwargs)
        result = await asyncio.shield(cancel_awaitable)
    except (JobNotFoundError, StaleJobError):
        return False
    result_state = getattr(result, "state", None)
    if isinstance(result_state, JobState):
        return result_state is JobState.CANCELLED
    return True


async def wait_foreground_job(
    event: Any,
    service: Any,
    job_id: str,
    *,
    timeout: float | None = None,
) -> Any:
    """等待前台 Job，同时监听 AstrBot 停止信号：未落地立即取消，已落地保留记录。"""
    if _event_stopped(event):
        await cancel_unsettled_job(service, job_id)
        raise ForegroundStopped()

    stop_signal = (
        active_event_registry.get_background_stop_signal(event)
        if event is not None
        else None
    )

    if stop_signal is None:
        try:
            return await service.wait(job_id, timeout=timeout)
        except asyncio.CancelledError:
            await cancel_unsettled_job(service, job_id)
            raise

    if stop_signal.is_set():
        await cancel_unsettled_job(service, job_id)
        raise ForegroundStopped()

    wait_task = asyncio.create_task(service.wait(job_id, timeout=timeout))
    stop_task = asyncio.create_task(stop_signal.wait())
    stopped = False
    try:
        done, _ = await asyncio.wait(
            {wait_task, stop_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if wait_task in done and (
            stop_task not in done
            or (not wait_task.cancelled() and wait_task.exception() is None)
        ):
            return wait_task.result()
        stopped = True
    except asyncio.CancelledError:
        stopped = True
        raise
    finally:
        for task in (wait_task, stop_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(wait_task, stop_task, return_exceptions=True)
        if stopped:
            await cancel_unsettled_job(service, job_id)
    raise ForegroundStopped()
