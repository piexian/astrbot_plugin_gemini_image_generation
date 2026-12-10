"""验证原生工具的任务记录、异常收尾和晚绑定。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

# 复用现有宿主 stub（mcp / astrbot 桩）与事件假对象。
from tests.test_llm_routing_and_tasks import _Event
from tl import v2_tool_delivery as delivery_module
from tl.background_tasks import BackgroundTaskManager
from tl.core.models import Job
from tl.core.requests import GenerationRequest
from tl.core.results import GenerationResult
from tl.core.states import JobState
from tl.v2_bridge import v2_failure_message
from tl.v2_tool_delivery import NativeToolBatchDelivery, NativeToolDelivery

SCENE = "后台任务"
TEST_IMAGE_PATH = __file__
TOTAL_TIMEOUT = 120
RESULT = GenerationResult(
    artifacts=("https://img.test/a.png", TEST_IMAGE_PATH),
    text="ok",
    provider="legacy",
    model="auto",
    candidate_id="cand-1",
    stats={"successful_model_alias": "别名"},
)


@pytest.fixture
def plugin(tmp_path):
    return SimpleNamespace(
        background_task_manager=BackgroundTaskManager(tmp_path / "bg"),
        image_generator=SimpleNamespace(total_timeout=TOTAL_TIMEOUT),
    )


def make_job(state=JobState.DELIVERY_PENDING, **fields):
    return Job(
        job_id="job-v2-1",
        request=GenerationRequest(prompt="draw", source="llm_tool"),
        state=state,
        **fields,
    )


async def new_record(plugin, event):
    record = await plugin.background_task_manager.create(
        session_id=event.unified_msg_origin,
        kind="single",
        routing_mode="full_polling",
        message="running",
    )
    return record["task_id"]


async def read_record(plugin, event, task_id):
    return await plugin.background_task_manager.get(task_id, event.unified_msg_origin)


# ===== 成功送达 =====


@pytest.mark.asyncio
async def test_deliver_finalizes_record_without_sending(plugin):
    event = _Event()
    task_id = await new_record(plugin, event)
    adapter = NativeToolDelivery(plugin, event, scene=SCENE)
    adapter.bind_record(task_id)

    await adapter.deliver(make_job(), RESULT)

    assert event.sent == []
    record = await read_record(plugin, event, task_id)
    assert record["status"] == "succeeded"
    assert record["message"] == "图片生成已完成，结果已返回主 Agent 处理"
    assert record["job_id"] == "job-v2-1"
    assert record["items"] == [
        {
            "name": "single",
            "success": True,
            "provider": "legacy",
            "model": "auto",
            "alias": "别名",
            "candidate_id": "cand-1",
            "delivery_success": True,
            "image_urls": ["https://img.test/a.png"],
            "image_paths": [TEST_IMAGE_PATH],
        }
    ]
    assert (record["completed_items"], record["succeeded_items"]) == (1, 1)
    assert record["failed_items"] == 0


@pytest.mark.asyncio
async def test_record_persistence_failure_does_not_fail_the_delivery(
    plugin, monkeypatch
):
    event = _Event()
    task_id = await new_record(plugin, event)
    adapter = NativeToolDelivery(plugin, event, scene=SCENE)
    adapter.bind_record(task_id)

    async def broken_save():
        raise OSError("disk full")

    monkeypatch.setattr(plugin.background_task_manager, "_save", broken_save)

    # 结果已送达：记录落盘失败只记日志，不能把投递改判为失败。
    await adapter.deliver(make_job(), RESULT)

    record = await read_record(plugin, event, task_id)
    assert record["status"] == "succeeded"


@pytest.mark.asyncio
async def test_deliver_failure_records_failed_job_without_sending(plugin):
    event = _Event()
    task_id = await new_record(plugin, event)
    adapter = NativeToolDelivery(plugin, event, scene=SCENE)
    adapter.bind_record(task_id)
    job = make_job(
        JobState.FAILED, error_code="provider_http_429", error_message="限流"
    )
    expected = v2_failure_message(job, total_timeout=TOTAL_TIMEOUT)

    await adapter.deliver_failure(job)

    assert event.sent == []
    record = await read_record(plugin, event, task_id)
    assert record["status"] == "failed"
    assert record["message"] == expected
    assert record["job_id"] == "job-v2-1"
    assert (record["completed_items"], record["failed_items"]) == (1, 1)
    assert record["items"][0]["success"] is False
    assert record["items"][0]["delivery_success"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "message"),
    [
        (JobState.CANCELLED, "图片生成已取消"),
        (JobState.INTERRUPTED, "图片生成已中断"),
        (JobState.ORPHANED, "图片生成已中断"),
    ],
)
async def test_deliver_failure_for_cancelled_or_interrupted_only_updates_record(
    plugin, state, message
):
    event = _Event()
    task_id = await new_record(plugin, event)
    adapter = NativeToolDelivery(plugin, event, scene=SCENE)
    adapter.bind_record(task_id)

    await adapter.deliver_failure(make_job(state))

    assert event.sent == []
    record = await read_record(plugin, event, task_id)
    assert record["status"] == "interrupted"
    assert record["message"] == message
    assert record["job_id"] == "job-v2-1"


# ===== 记录晚绑定 =====


@pytest.mark.asyncio
async def test_deliver_waits_for_late_record_binding(plugin):
    event = _Event()
    task_id = await new_record(plugin, event)
    adapter = NativeToolDelivery(plugin, event, scene=SCENE)

    task = asyncio.create_task(adapter.deliver(make_job(), RESULT))
    await asyncio.sleep(0.05)
    # 记录尚未绑定：不能碰记录，也不能带着空任务号先发出去。
    assert not task.done()
    assert (await read_record(plugin, event, task_id))["status"] == "running"

    adapter.bind_record(task_id)
    await asyncio.wait_for(task, 2)

    assert event.sent == []
    assert (await read_record(plugin, event, task_id))["status"] == "succeeded"


@pytest.mark.asyncio
async def test_deliver_failure_waits_for_late_record_binding(plugin):
    event = _Event()
    task_id = await new_record(plugin, event)
    adapter = NativeToolDelivery(plugin, event, scene=SCENE)

    task = asyncio.create_task(adapter.deliver_failure(make_job(JobState.CANCELLED)))
    await asyncio.sleep(0.05)
    assert not task.done()
    assert (await read_record(plugin, event, task_id))["status"] == "running"

    adapter.bind_record(task_id)
    await asyncio.wait_for(task, 2)

    assert (await read_record(plugin, event, task_id))["status"] == "interrupted"


@pytest.mark.asyncio
async def test_binding_timeout_does_not_update_another_record(plugin, monkeypatch):
    monkeypatch.setattr(delivery_module, "_RECORD_BIND_TIMEOUT_SECONDS", 0.05)
    event = _Event()
    task_id = await new_record(plugin, event)
    adapter = NativeToolDelivery(plugin, event, scene=SCENE)

    await asyncio.wait_for(adapter.deliver(make_job(), RESULT), 2)

    assert event.sent == []
    assert (await read_record(plugin, event, task_id))["status"] == "running"


@pytest.mark.asyncio
async def test_bind_none_releases_waiting_delivery_immediately(plugin):
    event = _Event()
    adapter = NativeToolDelivery(plugin, event, scene=SCENE)
    adapter.bind_record(None)

    # 默认的 30 秒等待不应触发：记录没建成时工具会绑定 None。
    await asyncio.wait_for(adapter.deliver(make_job(), RESULT), 2)

    assert event.sent == []


# ===== 批量进度与汇总 =====


def batch_child(job_id, name, count=1, state=JobState.RUNNING, **fields):
    return Job(
        job_id=job_id,
        request=GenerationRequest(
            prompt=name,
            source="llm_batch",
            image_count=count,
            metadata={"item_name": name},
        ),
        state=state,
        **fields,
    )


async def new_batch_record(plugin, event, total=2):
    record = await plugin.background_task_manager.create(
        session_id=event.unified_msg_origin,
        kind="batch",
        routing_mode="full_polling",
        message="running",
        total_items=total,
    )
    return record["task_id"]


@pytest.mark.asyncio
async def test_batch_records_partial_result_and_child_errors(plugin):
    event = _Event()
    task_id = await new_batch_record(plugin, event)
    adapter = NativeToolBatchDelivery(plugin, event)
    adapter.bind_record(task_id)
    parent = make_job()
    first = batch_child("child-1", "第一张", 2)
    second = batch_child(
        "child-2", "第二张", state=JobState.FAILED, error_message="上游失败"
    )

    await adapter.child_started(parent, first)
    assert (await read_record(plugin, event, task_id))["current_item"] == "第一张"
    await adapter.child_finished(parent, first, RESULT)
    await adapter.child_finished(parent, second, None)
    await adapter.deliver(
        parent, GenerationResult(artifacts=RESULT.artifacts, partial=True)
    )

    assert event.sent == []
    record = await read_record(plugin, event, task_id)
    assert record["status"] == "partial_success"
    assert record["completed_items"] == 2
    assert record["succeeded_items"] == 1
    assert record["failed_items"] == 1
    assert record["current_item"] is None
    assert record["items"][0]["provider"] == "legacy"
    assert record["items"][0]["alias"] == "别名"
    assert record["items"][1]["error"] == "上游失败"


@pytest.mark.asyncio
@pytest.mark.parametrize("stopped", [False, True])
async def test_batch_failure_records_result_without_sending(plugin, stopped):
    event = _Event()
    event.get_extra = {"agent_stop_requested": stopped}.get
    task_id = await new_batch_record(plugin, event, total=1)
    adapter = NativeToolBatchDelivery(plugin, event)
    adapter.bind_record(task_id)
    parent = make_job(JobState.FAILED, error_code="batch_all_failed")
    child = batch_child(
        "child-1", "失败项", state=JobState.FAILED, error_message="没有图片"
    )
    await adapter.child_finished(parent, child, None)

    await adapter.deliver_failure(parent)

    record = await read_record(plugin, event, task_id)
    assert record["status"] == "failed"
    assert record["message"] == (
        "批量生成失败，已按停止请求关闭回灌"
        if stopped
        else "批量生成失败，结果已返回主 Agent 处理"
    )
    assert record["failed_items"] == 1
    assert event.sent == []


@pytest.mark.asyncio
async def test_batch_parent_failure_with_output_still_marks_failed(plugin):
    event = _Event()
    task_id = await new_batch_record(plugin, event, total=1)
    adapter = NativeToolBatchDelivery(plugin, event)
    adapter.bind_record(task_id)
    parent = make_job(JobState.FAILED, error_code="store_failed")
    await adapter.child_finished(parent, batch_child("child-1", "已产出", 2), RESULT)

    await adapter.deliver_failure(parent)

    assert event.sent == []
    assert (await read_record(plugin, event, task_id))["status"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [JobState.CANCELLED, JobState.INTERRUPTED])
async def test_batch_delivery_interruption_does_not_send(plugin, state):
    event = _Event()
    task_id = await new_batch_record(plugin, event, total=1)
    adapter = NativeToolBatchDelivery(plugin, event)
    adapter.bind_record(task_id)

    await adapter.deliver_failure(make_job(state))

    assert event.sent == []
    record = await read_record(plugin, event, task_id)
    assert record["status"] == "interrupted"
    expected = "批量生成已取消" if state is JobState.CANCELLED else "批量生成已中断"
    assert record["message"] == expected


@pytest.mark.asyncio
async def test_deliver_when_event_stopped_keeps_record(plugin):
    event = _Event()
    event.get_extra = lambda key, default=None: (
        True if key == "agent_stop_requested" else default
    )
    task_id = await new_record(plugin, event)
    adapter = NativeToolDelivery(plugin, event, scene=SCENE)
    adapter.bind_record(task_id)

    await adapter.deliver(make_job(), RESULT)

    assert event.sent == []
    record = await read_record(plugin, event, task_id)
    assert record["status"] == "succeeded"
    assert "关闭回灌" in record["message"]
    assert record["items"][0]["delivery_success"] is False
    assert record["items"][0]["image_urls"] == ["https://img.test/a.png"]
    assert record["items"][0]["image_paths"] == [TEST_IMAGE_PATH]


@pytest.mark.asyncio
async def test_batch_deliver_when_event_stopped_keeps_record(plugin):
    event = _Event()
    event.get_extra = lambda key, default=None: (
        True if key == "agent_stop_requested" else default
    )
    task_id = await new_batch_record(plugin, event, total=1)
    adapter = NativeToolBatchDelivery(plugin, event)
    adapter.bind_record(task_id)
    parent = make_job(JobState.DELIVERY_PENDING)
    await adapter.child_finished(parent, batch_child("child-1", "猫", 1), RESULT)

    await adapter.deliver(parent, RESULT)

    assert event.sent == []
    record = await read_record(plugin, event, task_id)
    assert record["status"] == "succeeded"
    assert "关闭回灌" in record["message"]
    assert record["items"][0]["image_urls"] == ["https://img.test/a.png"]
    assert record["items"][0]["image_paths"] == [TEST_IMAGE_PATH]
