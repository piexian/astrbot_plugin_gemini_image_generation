"""WebUI 经真实 v2 栈提交、投影与归档的端到端测试。"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_scheduler_batch import BatchProvider, child, eventually, parent
from tests.test_web_studio_service import _config, _png
from tl.core.errors import (
    CoreError,
    QueueFullError,
    QuotaExceededError,
    ReferenceResolveError,
    ServiceClosedError,
    StudioBusyError,
)
from tl.core.job_store import SQLiteJobStore
from tl.core.requests import GenerationRequest
from tl.core.scheduler import JobScheduler
from tl.core.stack import build_generation_stack
from tl.generation_tracker import TERMINAL_STATUSES, GenerationTracker
from tl.v2_admission import (
    CompositeAdmissionLimiter,
    LegacyFifoLimiter,
    RateLimiterQuota,
    StudioAdmissionLimiter,
)
from tl.v2_tracking import TrackerProjection
from tl.web_studio_service import StudioServiceError, WebStudioService


class OutputClient:
    def __init__(self, data_dir: Path, *, gate: asyncio.Event | None = None):
        self.data_dir = data_dir
        self.gate = gate
        self.started = asyncio.Event()
        self.configs = []

    async def generate_image(self, config, **kwargs):
        self.configs.append(config)
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        output = _png(
            self.data_dir / f"output-{len(self.configs)}.png", len(self.configs)
        )
        return [], [str(output)], "done", None


class RecordingQuota:
    def __init__(self):
        self.calls = []
        self.refunds = []

    async def acquire(self, umo, *, cost=1, event=None, plugin_id=None):
        scope = "plugin" if plugin_id else ("global" if umo is None else "session")
        self.calls.append({"umo": umo, "cost": cost, "scope": scope})
        return SimpleNamespace(allowed=True, token=f"token-{len(self.calls)}")

    async def refund(self, token):
        self.refunds.append(token)


class ForbiddenLegacyLimiter:
    async def acquire(self, *args, **kwargs):
        raise AssertionError("v2 不得调用旧限流器")


async def make_env(
    tmp_path,
    client,
    *,
    config=None,
    quota=None,
    studio_maximum=2,
):
    tracker = GenerationTracker(tmp_path, 30)
    studio = WebStudioService(client, tracker, config or _config(), tmp_path)
    rate_limiter = quota or RecordingQuota()
    stack = build_generation_stack(
        client,
        [{"provider": "legacy", "model": "auto"}],
        tmp_path / "v2",
        (),
        quota=RateLimiterQuota(lambda: rate_limiter),
        limiter=CompositeAdmissionLimiter(
            StudioAdmissionLimiter(lambda: studio_maximum),
            LegacyFifoLimiter(lambda: None),
        ),
        observers=[TrackerProjection(tracker, studio.archive_images)],
    )
    studio._v2_service_provider = lambda: stack
    studio.rate_limiter = ForbiddenLegacyLimiter()
    return SimpleNamespace(tracker=tracker, studio=studio, v2=stack, client=client)


async def close_env(env):
    await env.v2.close()
    await env.studio.close()
    await env.tracker.close()


def forbid_legacy_execution(monkeypatch, studio):
    def fail(*args, **kwargs):
        raise AssertionError("v2 不得调用旧调度私有方法")

    for name in (
        "_admit",
        "_attach",
        "_start_single",
        "_start_batch",
        "_run_single",
        "_run_batch",
        "_execute_generation",
    ):
        monkeypatch.setattr(studio, name, fail, raising=False)


@pytest.mark.asyncio
async def test_single_v2_fills_archives_and_bypasses_legacy_entry(
    tmp_path, monkeypatch
):
    client = OutputClient(tmp_path)
    quota = RecordingQuota()
    env = await make_env(tmp_path, client, quota=quota)
    forbid_legacy_execution(monkeypatch, env.studio)
    try:
        accepted = await env.studio.generate({"prompt": "draw", "image_count": 2})
        assert accepted["job_id"]
        assert env.studio.closed is False

        snapshot = await env.v2.wait(accepted["job_id"])
        assert snapshot.state.value == "succeeded"
        record = env.tracker.get(accepted["job_id"])
        assert record["status"] == "succeeded"
        assert record["requested_images"] == 2
        assert record["generated_images"] == 2
        assert len(record["images"]) == 2
        assert all(
            (env.studio.gallery_dir / name).is_file() for name in record["images"]
        )
        assert [config.image_count for config in client.configs] == [2, 1]
        assert all(config.route_all_candidates for config in client.configs)
        assert all(
            config.requested_candidate_id == "google#1" for config in client.configs
        )
        assert quota.calls == [{"umo": None, "cost": 1, "scope": "global"}]
    finally:
        await close_env(env)


@pytest.mark.asyncio
async def test_batch_v2_links_children_and_aggregates_studio_history(
    tmp_path, monkeypatch
):
    client = OutputClient(tmp_path)
    quota = RecordingQuota()
    env = await make_env(tmp_path, client, quota=quota)
    forbid_legacy_execution(monkeypatch, env.studio)
    try:
        accepted = await env.studio.generate(
            {
                "batch": [
                    {"name": "a", "prompt": "a", "image_count": 1},
                    {"name": "b", "prompt": "b", "image_count": 2},
                ]
            }
        )
        assert len(accepted["item_job_ids"]) == 2
        snapshot = await env.v2.wait(accepted["job_id"])
        assert snapshot.state.value == "succeeded"

        parent = env.tracker.get(accepted["job_id"])
        children = [env.tracker.get(job_id) for job_id in accepted["item_job_ids"]]
        assert parent["status"] == "succeeded"
        assert parent["generated_images"] == 3
        assert parent["images"] == []
        assert [child["parent_job_id"] for child in children] == [
            accepted["job_id"]
        ] * 2
        assert [child["item_name"] for child in children] == ["a", "b"]
        assert [child["status"] for child in children] == ["succeeded", "succeeded"]
        assert [child["generated_images"] for child in children] == [1, 2]
        assert sum(len(child["images"]) for child in children) == 3
        assert quota.calls == [{"umo": None, "cost": 2, "scope": "global"}]
        assert env.studio.closed is False
    finally:
        await close_env(env)


@pytest.mark.asyncio
async def test_upload_lease_is_released_after_reference_ingest(tmp_path):
    gate = asyncio.Event()
    client = OutputClient(tmp_path, gate=gate)
    env = await make_env(tmp_path, client)
    env.studio.upload_dir.mkdir()
    upload = _png(env.studio.upload_dir / "ref.png")
    try:
        accepted = await env.studio.generate(
            {"prompt": "edit", "upload_names": [upload.name]}
        )
        assert env.studio._upload_ref_counts == {}
        await asyncio.wait_for(client.started.wait(), 5)
        reference = Path(client.configs[0].reference_images[0])
        assert reference != upload
        assert reference.is_file()
        gate.set()
        await env.v2.wait(accepted["job_id"])
        assert env.tracker.get(accepted["job_id"])["status"] == "succeeded"
    finally:
        gate.set()
        await close_env(env)


@pytest.mark.asyncio
async def test_reference_ingest_read_failure_maps_to_404_and_releases(tmp_path):
    client = OutputClient(tmp_path)
    env = await make_env(tmp_path, client)
    env.studio.upload_dir.mkdir()
    upload = _png(env.studio.upload_dir / "ref.png")

    async def fail_ingest(*args, **kwargs):
        raise ReferenceResolveError("读取本地参考图失败: ref.png")

    env.studio._v2_service_provider = lambda: SimpleNamespace(
        prepare_references=fail_ingest
    )
    try:
        with pytest.raises(StudioServiceError) as caught:
            await env.studio.generate({"prompt": "edit", "upload_names": [upload.name]})
        assert caught.value.status_code == 404
        assert caught.value.message == "参考图片不存在或正在清理，请重新选择"
        assert env.studio._upload_ref_counts == {}
    finally:
        await close_env(env)


@pytest.mark.asyncio
async def test_quota_rejection_maps_to_429_with_details(tmp_path):
    class DeniedQuota:
        async def acquire(self, umo, *, cost=1, event=None, plugin_id=None):
            raise QuotaExceededError(
                "额度不足", details={"scope": "global", "retry_after": 7}
            )

    env = await make_env(tmp_path, OutputClient(tmp_path), quota=DeniedQuota())
    try:
        with pytest.raises(StudioServiceError) as caught:
            await env.studio.generate({"prompt": "draw"})
        assert caught.value.status_code == 429
        assert caught.value.data == {"scope": "global", "retry_after": 7}
        assert env.tracker.active_and_recent() == []
    finally:
        await close_env(env)


@pytest.mark.asyncio
async def test_studio_capacity_rejection_maps_to_429(tmp_path):
    gate = asyncio.Event()
    client = OutputClient(tmp_path, gate=gate)
    env = await make_env(
        tmp_path,
        client,
        config=_config(webui_max_concurrent_jobs=1),
        studio_maximum=1,
    )
    try:
        accepted = await env.studio.generate({"prompt": "first"})
        await asyncio.wait_for(client.started.wait(), 5)
        with pytest.raises(StudioServiceError, match="并发上限") as caught:
            await env.studio.generate({"prompt": "second"})
        assert caught.value.status_code == 429
        gate.set()
        await env.v2.wait(accepted["job_id"])
        assert len(client.configs) == 1
    finally:
        gate.set()
        await close_env(env)


@pytest.mark.asyncio
async def test_missing_v2_service_rejects_with_503(tmp_path):
    """v2 是唯一执行链路：未装配生成服务时直接拒绝，不再回退旧运行时任务。"""

    client = OutputClient(tmp_path)
    tracker = GenerationTracker(tmp_path, 20)
    studio = WebStudioService(
        client, tracker, _config(), tmp_path, v2_service_provider=lambda: None
    )
    try:
        with pytest.raises(StudioServiceError) as caught:
            await studio.generate({"prompt": "draw"})
        assert caught.value.status_code == 503
        assert caught.value.message == "生成服务尚未初始化"
        assert client.configs == []
        assert tracker.active_and_recent() == []
    finally:
        await studio.close()
        await tracker.close()


@pytest.mark.asyncio
async def test_v2_close_marks_studio_history_interrupted(tmp_path):
    gate = asyncio.Event()
    client = OutputClient(tmp_path, gate=gate)
    env = await make_env(tmp_path, client)
    try:
        accepted = await env.studio.generate({"prompt": "draw"})
        await asyncio.wait_for(client.started.wait(), 5)
        await env.v2.close()
        record = env.tracker.get(accepted["job_id"])
        assert record["status"] == "interrupted"
        assert record["status"] in TERMINAL_STATUSES
    finally:
        gate.set()
        await close_env(env)


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (QueueFullError("队列已满"), 429),
        (ServiceClosedError("服务关闭"), 503),
        (CoreError("请求无效"), 400),
    ],
)
def test_v2_submit_error_mapping(error, status):
    mapped = WebStudioService._map_v2_error(error)
    assert isinstance(mapped, StudioServiceError)
    assert mapped.status_code == status
    assert mapped.message == error.message


def _studio_request(metadata=None):
    return GenerationRequest(prompt="draw", source="webui", metadata=metadata or {})


@pytest.mark.asyncio
async def test_studio_limiter_scopes_capacity_and_releases_idempotently():
    limiter = StudioAdmissionLimiter(lambda: 1)
    assert limiter.reserve(_studio_request()) is None
    reservation = limiter.reserve(_studio_request({"studio_admission": True}))
    with pytest.raises(StudioBusyError, match="并发上限"):
        limiter.reserve(_studio_request({"studio_admission": True}))

    reservation.release()
    reservation.release()
    assert limiter._active == 0
    assert limiter.reserve(_studio_request({"studio_admission": True})) is not None


@pytest.mark.asyncio
async def test_composite_limiter_rolls_back_and_scopes_in_order():
    events = []

    class Reservation:
        def __init__(self, name):
            self.name = name

        @contextmanager
        def runtime_scope(self):
            events.append(f"enter-{self.name}")
            yield
            events.append(f"exit-{self.name}")

        async def release(self):
            events.append(f"release-{self.name}")

    class Component:
        def __init__(self, name, error=None):
            self.name = name
            self.error = error

        async def reserve(self, request, admission=None):
            events.append(f"reserve-{self.name}")
            if self.error:
                raise self.error
            return Reservation(self.name)

    composite = CompositeAdmissionLimiter(Component("a"), Component("b"))
    reservation = await composite.reserve(_studio_request())
    with reservation.runtime_scope():
        pass
    await reservation.release()
    await reservation.release()
    assert events == [
        "reserve-a",
        "reserve-b",
        "enter-a",
        "enter-b",
        "exit-b",
        "exit-a",
        "release-a",
        "release-b",
    ]

    events.clear()
    failing = CompositeAdmissionLimiter(
        Component("a"), Component("b", RuntimeError("full"))
    )
    with pytest.raises(RuntimeError, match="full"):
        await failing.reserve(_studio_request())
    assert events == ["reserve-a", "reserve-b", "release-a"]


@pytest.mark.asyncio
async def test_batch_parent_holds_one_studio_slot_until_completion(tmp_path):
    gate = asyncio.Event()
    studio = StudioAdmissionLimiter(lambda: 1)
    limiter = CompositeAdmissionLimiter(studio, LegacyFifoLimiter(lambda: None))
    store = SQLiteJobStore(tmp_path)
    scheduler = JobScheduler(store, provider=BatchProvider(gate=gate), limiter=limiter)
    children = [child("a"), child("b")]

    def studio_parent():
        base = parent(children, cost=2)
        return replace(base, metadata={**base.metadata, "studio_admission": True})

    try:
        first = await scheduler.submit_batch(studio_parent(), children, concurrency=2)
        await eventually(lambda: studio._active == 1)
        with pytest.raises(StudioBusyError):
            await scheduler.submit_batch(studio_parent(), children, concurrency=2)
        assert studio._active == 1

        gate.set()
        await scheduler.wait(first.job_id)
        assert studio._active == 0
        second = await scheduler.submit_batch(studio_parent(), children, concurrency=2)
        await scheduler.wait(second.job_id)
        assert studio._active == 0
    finally:
        gate.set()
        await scheduler.close()
