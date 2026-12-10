"""原生后台工具的调度器投递适配器，只更新任务记录。"""

from __future__ import annotations

import asyncio
from typing import Any

from astrbot.api import logger

from .background_dispatch import single_task_record_changes
from .background_notify import _event_stopped
from .batch_generation import batch_item_name, batch_item_result
from .core.states import JobState
from .v2_bridge import job_deadline_seconds, v2_failure_message

# 工具建好后台记录后才调用 bind_record；投递最多等这么久，超时就不带任务号继续。
_RECORD_BIND_TIMEOUT_SECONDS = 30.0
_CANCELLED_MESSAGE = "图片生成已取消"
_INTERRUPTED_MESSAGE = "图片生成已中断"


class _TaskRecordDelivery:
    """等工具绑定任务记录后，将调度器的投递结果写入该记录。"""

    def __init__(self, plugin: Any, event: Any, *, scene: str) -> None:
        self._plugin = plugin
        self._event = event
        self._scene = scene
        self._task_id: str | None = None
        self._bound = asyncio.Event()

    def bind_record(self, task_id: str | None) -> None:
        """绑定后台记录；task_id 为 None 表示记录没建成，投递不必再等。"""

        self._task_id = task_id
        self._bound.set()

    async def _wait_record(self) -> str | None:
        if not self._bound.is_set():
            try:
                await asyncio.wait_for(
                    self._bound.wait(), timeout=_RECORD_BIND_TIMEOUT_SECONDS
                )
            except asyncio.TimeoutError:
                logger.warning(f"[{self._scene}] 等待后台记录绑定超时，不带任务号继续")
        return self._task_id

    async def _update_record(
        self, task_id: str | None, job: Any, changes: dict[str, Any]
    ) -> None:
        if not task_id:
            return
        # 记录落盘失败只记日志（best_effort）：不能把已送达的结果改判为投递失败。
        await self._plugin.background_task_manager.update(
            task_id, best_effort=True, job_id=job.job_id, **changes
        )

    def _total_timeout(self) -> int:
        return self._plugin.image_generator.total_timeout

    def _failure_timeout(self, job: Any) -> int:
        """失败文案里的时限取任务自身截止时间，取不到才回退配置值。"""

        return job_deadline_seconds(job) or self._total_timeout()


class NativeToolBatchDelivery(_TaskRecordDelivery):
    """累计子项进度并收尾批量任务记录，由工具返回汇总结果。"""

    def __init__(self, plugin: Any, event: Any) -> None:
        super().__init__(plugin, event, scene="批量任务")
        self._child_order: list[str] = []
        self._results: dict[str, dict[str, Any]] = {}

    def _remember_child(self, child_job: Any) -> None:
        if child_job.job_id not in self._child_order:
            self._child_order.append(child_job.job_id)

    def _ordered_results(self) -> list[dict[str, Any]]:
        return [
            self._results[job_id]
            for job_id in self._child_order
            if job_id in self._results
        ]

    async def child_started(self, parent_job: Any, child_job: Any) -> None:
        self._remember_child(child_job)
        task_id = await self._wait_record()
        await self._update_record(
            task_id, parent_job, {"current_item": batch_item_name(child_job)}
        )
        logger.debug(
            f"[批量任务] 子项开始: parent_job_id={getattr(parent_job, 'job_id', None)}, "
            f"child_job_id={getattr(child_job, 'job_id', None)}, progress={len(self._results)}/{len(self._child_order)}"
        )

    async def child_finished(
        self, parent_job: Any, child_job: Any, result: Any
    ) -> None:
        self._remember_child(child_job)
        self._results[child_job.job_id] = batch_item_result(child_job, result)
        await self._update_progress(parent_job)
        logger.debug(
            f"[批量任务] 子项完成: parent_job_id={getattr(parent_job, 'job_id', None)}, "
            f"child_job_id={getattr(child_job, 'job_id', None)}, progress={len(self._results)}/{len(self._child_order)}"
        )

    async def _update_progress(self, parent_job: Any) -> None:
        task_id = await self._wait_record()
        results = self._ordered_results()
        succeeded = sum(bool(item["success"]) for item in results)
        await self._update_record(
            task_id,
            parent_job,
            {
                "completed_items": len(results),
                "succeeded_items": succeeded,
                "failed_items": len(results) - succeeded,
                "items": results,
                "current_item": None,
            },
        )

    async def deliver(self, job: Any, result: Any) -> None:
        await self._finalize_record(await self._wait_record(), job)

    async def deliver_failure(self, job: Any) -> None:
        task_id = await self._wait_record()
        if job.state is JobState.FAILED:
            await self._finalize_record(task_id, job, force_failed=True)
            return
        await self._update_record(
            task_id,
            job,
            {
                "status": "interrupted",
                "message": "批量生成已取消"
                if job.state is JobState.CANCELLED
                else "批量生成已中断",
                "current_item": None,
            },
        )

    async def _finalize_record(
        self,
        task_id: str | None,
        job: Any,
        *,
        force_failed: bool = False,
    ) -> None:
        results = self._ordered_results()
        succeeded = sum(bool(item["success"]) for item in results)
        generated = sum(int(item["generated_images"]) for item in results)
        if force_failed:
            status = "failed"
        elif succeeded == len(results):
            status = "succeeded"
        elif generated:
            status = "partial_success"
        else:
            status = "failed"
        outcome = "批量生成失败" if force_failed else "批量生成已完成"
        if _event_stopped(self._event):
            message = f"{outcome}，已按停止请求关闭回灌"
            if not force_failed:
                message += "；可查询任务获取图片 URL/路径"
        else:
            message = f"{outcome}，结果已返回主 Agent 处理"
        await self._update_record(
            task_id,
            job,
            {
                "status": status,
                "message": message,
                "current_item": None,
                "completed_items": len(results),
                "succeeded_items": succeeded,
                "failed_items": len(results) - succeeded,
                "items": results,
            },
        )


class NativeToolDelivery(_TaskRecordDelivery):
    """收尾单图任务记录，由宿主负责唤醒主 Agent。"""

    async def deliver(self, job: Any, result: Any) -> None:
        """Job 成功：写入结果与图片位置；会话已停止时按关闭回灌口径收尾。"""
        task_id = await self._wait_record()
        callback_stopped = _event_stopped(self._event)
        logger.info(
            f"[{self._scene}] 原生后台结果收尾: job_id={getattr(job, 'job_id', None)}, "
            f"task_id={task_id}, state={getattr(job, 'state', None)}, stopped={callback_stopped}"
        )
        message = (
            "图片生成已完成，已按停止请求关闭回灌；可查询任务获取图片 URL/路径"
            if callback_stopped
            else "图片生成已完成，结果已返回主 Agent 处理"
        )
        changes = single_task_record_changes(
            result, message=message, delivered=not callback_stopped
        )
        await self._update_record(task_id, job, changes)

    async def deliver_failure(self, job: Any) -> None:
        """记录生成失败或中断，错误信息由工具返回给宿主。"""
        task_id = await self._wait_record()
        logger.warning(
            f"[{self._scene}] 原生后台任务终态: job_id={getattr(job, 'job_id', None)}, "
            f"task_id={task_id}, state={getattr(job, 'state', None)}, error_code={getattr(job, 'error_code', None)}"
        )
        if job.state is JobState.FAILED:
            message = v2_failure_message(job, total_timeout=self._failure_timeout(job))
            changes = single_task_record_changes(None, message=message, delivered=False)
        else:
            changes = {
                "status": "interrupted",
                "message": (
                    _CANCELLED_MESSAGE
                    if job.state is JobState.CANCELLED
                    else _INTERRUPTED_MESSAGE
                ),
            }
        await self._update_record(task_id, job, changes)
