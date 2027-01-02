from __future__ import annotations

import asyncio
import base64
import os
import struct
import threading
import time
import zlib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from tl.core.stack import build_generation_stack
from tl.generation_tracker import GenerationTracker
from tl.plugin_config import ConfigLoader, ProviderCandidate
from tl.provider_capabilities import candidate_reference_limit
from tl.provider_metadata import get_provider_spec
from tl.v2_admission import (
    CompositeAdmissionLimiter,
    RateLimiterQuota,
    StudioAdmissionLimiter,
)
from tl.v2_tracking import TrackerProjection
from tl.web_studio_service import StudioServiceError, WebStudioService


def _config(**overrides):
    values = {
        "webui_gallery_max_size_mb": 512,
        "webui_upload_max_mb": 20,
        "webui_max_concurrent_jobs": 2,
        "webui_batch_total_budget": 40,
        "batch_max_tasks": 20,
        "batch_concurrency": 3,
        "max_attempts_per_key": 3,
        "total_timeout": 120,
        "provider_candidates": [
            ProviderCandidate(
                id="google#1",
                api_type="google",
                settings={"api_keys": ["key"], "model": "image-model"},
                supports_image_edit=True,
            )
        ],
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _png(path: Path, value: int = 0) -> Path:
    image = np.full((4, 4, 3), value, dtype=np.uint8)
    assert cv2.imwrite(str(path), image)
    return path


def test_webui_config_values_are_clamped() -> None:
    config = ConfigLoader(
        {
            "webui": {
                "history_enabled": "false",
                "history_max_records": 1,
                "gallery_max_size_mb": 0,
                "upload_max_mb": 1000,
                "max_concurrent_jobs": 0,
                "batch_total_budget": 999,
            }
        }
    ).load()

    assert config.webui_history_enabled is False
    assert config.webui_history_max_records == 50
    assert config.webui_gallery_max_size_mb == 0
    assert config.webui_upload_max_mb == 64
    assert config.webui_max_concurrent_jobs == 1
    assert config.webui_batch_total_budget == 200


@pytest.mark.parametrize("value", [True, 1.0, "1.0", "2e0"])
def test_image_count_rejects_non_integer_representations(tmp_path, value) -> None:
    service = WebStudioService(
        None, GenerationTracker(tmp_path, 20), _config(), tmp_path
    )

    with pytest.raises(StudioServiceError, match="image_count"):
        service.validate_payload({"prompt": "draw", "image_count": value})


async def _wait_terminal(tracker: GenerationTracker, job_id: str) -> dict:
    for _ in range(200):
        record = tracker.get(job_id)
        if record and record["status"] != "running":
            return record
        await asyncio.sleep(0.01)
    raise AssertionError("job did not finish")


async def _inline_to_thread(function, /, *args, **kwargs):
    return function(*args, **kwargs)


class _SequenceClient:
    def __init__(self, results) -> None:
        self.results = list(results)
        self.counts = []
        self.seeds = []
        self.provider_settings = []

    async def generate_image(self, config, **kwargs):
        self.counts.append(config.image_count)
        self.seeds.append(config.seed)
        self.provider_settings.append(config.provider_settings)
        return self.results.pop(0)


class _RecordingQuota:
    """记录额度调用；默认放行。"""

    def __init__(self, allowed=True) -> None:
        self.allowed = allowed
        self.calls = []
        self.refunds = []

    async def acquire(self, umo, *, cost=1, event=None, plugin_id=None):
        scope = "plugin" if plugin_id else ("global" if umo is None else "session")
        self.calls.append({"umo": umo, "cost": cost, "scope": scope})
        if not self.allowed:
            return SimpleNamespace(
                allowed=False,
                message="global exhausted",
                scope="global",
                retry_after=17,
                token=None,
            )
        return SimpleNamespace(
            allowed=True, message=None, scope=scope, retry_after=0, token="token-1"
        )

    async def refund(self, token):
        self.refunds.append(token)


async def _start_v2(service, tracker, client=None, *, v2=None, rate_limiter=None):
    """给已在用的 WebStudioService 装配 v2 栈；client 晚绑定，替换 service.api_client 即生效。"""

    quota = rate_limiter or _RecordingQuota()
    if client is not None:
        service.api_client = client
    stack = v2 or build_generation_stack(
        lambda: service.api_client,
        [{"provider": "legacy", "model": "auto"}],
        service.data_dir / "v2",
        (),
        quota=RateLimiterQuota(lambda: quota),
        limiter=CompositeAdmissionLimiter(
            StudioAdmissionLimiter(
                lambda: int(getattr(service.config, "webui_max_concurrent_jobs", 2))
            ),
        ),
        observers=[TrackerProjection(tracker, service.archive_images)],
    )
    service._v2_service_provider = lambda: stack
    env = SimpleNamespace(v2=stack, quota=quota, tracker=tracker)
    return env


async def _close_v2(env):
    await env.v2.close()
    await env.tracker.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate_refs", [False, True])
async def test_single_generation_loops_until_target(
    tmp_path, monkeypatch, duplicate_refs
) -> None:
    import tl.web_studio_service as studio_module

    messages: list[str] = []
    monkeypatch.setattr(
        studio_module,
        "logger",
        SimpleNamespace(
            debug=messages.append,
            info=messages.append,
            warning=messages.append,
            error=messages.append,
        ),
    )
    paths = [_png(tmp_path / f"{index}.png", index) for index in range(3)]
    client = _SequenceClient(
        [
            (
                [str(paths[0]), str(path), str(path)] if duplicate_refs else [],
                [str(path)],
                None,
                None,
            )
            for path in paths
        ]
    )
    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(client, tracker, _config(), tmp_path)
    env = await _start_v2(service, tracker, client)
    try:
        accepted = await service.generate({"prompt": "draw", "image_count": 3})
        await env.v2.wait(accepted["job_id"])
        record = tracker.get(accepted["job_id"])

        # v2 由 legacy 适配器补齐剩余张数，逐轮请求剩余张数。
        assert client.counts == [3, 2, 1]
        assert record["status"] == "succeeded"
        assert record["generated_images"] == 3
        assert all((tmp_path / "gallery" / name).is_file() for name in record["images"])
        joined = "\n".join(messages)
        assert f"工作台任务已受理: job_id={accepted['job_id']}" in joined
        assert "目标张数=3, 批量条目数=0" in joined
        assert "gallery 归档完成: 张数=3" in joined
    finally:
        await _close_v2(env)


@pytest.mark.asyncio
async def test_generation_with_some_images_is_partial_success(tmp_path) -> None:
    path = _png(tmp_path / "one.png")
    client = _SequenceClient([([], [str(path)], "first", None), ([], [], None, None)])
    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(client, tracker, _config(), tmp_path)
    env = await _start_v2(service, tracker, client)
    try:
        accepted = await service.generate({"prompt": "draw", "image_count": 2})
        await env.v2.wait(accepted["job_id"])
        record = tracker.get(accepted["job_id"])

        assert record["status"] == "partial_success"
        assert record["generated_images"] == 1
    finally:
        await _close_v2(env)


@pytest.mark.asyncio
async def test_concurrency_limit_rejects_without_queueing(tmp_path) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class BlockingClient:
        async def generate_image(self, config, **kwargs):
            started.set()
            await release.wait()
            return [], [], None, None

    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(
        BlockingClient(),
        tracker,
        _config(webui_max_concurrent_jobs=1),
        tmp_path,
    )
    env = await _start_v2(service, tracker)
    try:
        await service.generate({"prompt": "first"})
        await started.wait()

        with pytest.raises(StudioServiceError) as exc_info:
            await service.generate({"prompt": "second"})
        assert exc_info.value.status_code == 429
        assert "并发上限" in exc_info.value.message
    finally:
        release.set()
        await _close_v2(env)


@pytest.mark.asyncio
async def test_batch_budget_is_validated_before_start(tmp_path) -> None:
    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(
        _SequenceClient([]),
        tracker,
        _config(webui_batch_total_budget=4),
        tmp_path,
    )

    with pytest.raises(StudioServiceError) as exc_info:
        await service.generate(
            {
                "batch": [
                    {"name": "one", "prompt": "1", "image_count": 3},
                    {"name": "two", "prompt": "2", "image_count": 2},
                ]
            }
        )
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_archive_supports_local_and_remote_sources(tmp_path, monkeypatch) -> None:
    local = _png(tmp_path / "local.png", 1)
    ok, encoded = cv2.imencode(".png", np.ones((3, 3, 3), dtype=np.uint8))
    assert ok
    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(None, tracker, _config(), tmp_path)

    async def fake_download(url: str, *, candidate_id=None) -> bytes:
        return encoded.tobytes()

    monkeypatch.setattr(service, "_download_remote_image", fake_download)
    names = await service.archive_images(
        ["https://example.test/image.png"], [str(local)]
    )

    assert len(names) == 2
    assert all((tmp_path / "gallery" / name).is_file() for name in names)


@pytest.mark.asyncio
async def test_archive_accepts_file_uri_sources(tmp_path) -> None:
    """POSIX 供应商返回 file:/// 绝对 URI 时必须能读盘归档，
    不得被历史 source[8:] 切片截掉根目录。"""
    local = _png(tmp_path / "generated.png", 3)
    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(None, tracker, _config(), tmp_path)

    names = await service.archive_sources([Path(local).as_uri()])

    assert len(names) == 1
    archived = tmp_path / "gallery" / names[0]
    assert archived.is_file()
    assert archived.read_bytes() == local.read_bytes()


@pytest.mark.asyncio
async def test_archive_download_does_not_hold_gallery_lock(
    tmp_path, monkeypatch
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    data = _png(tmp_path / "download.png").read_bytes()

    async def fake_download(url: str, *, candidate_id=None) -> bytes:
        started.set()
        await release.wait()
        return data

    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(None, tracker, _config(), tmp_path)
    monkeypatch.setattr(service, "_download_remote_image", fake_download)

    task = asyncio.create_task(
        service.archive_sources(["https://example.test/blocked.png"])
    )
    await asyncio.wait_for(started.wait(), timeout=0.5)
    await asyncio.wait_for(service.enforce_gallery_quota(), timeout=0.2)
    assert not task.done()

    release.set()
    names = await task
    assert len(names) == 1
    assert (service.gallery_dir / names[0]).is_file()


@pytest.mark.asyncio
async def test_archive_downloads_are_limited_and_keep_input_order(
    tmp_path, monkeypatch
) -> None:
    sources = [f"https://example.test/{index}.png" for index in range(8)]
    data_by_source = {
        source: _png(tmp_path / f"source-{index}.png", index).read_bytes()
        for index, source in enumerate(sources)
    }
    active = 0
    peak = 0
    counter_lock = asyncio.Lock()

    async def fake_download(url: str, *, candidate_id=None) -> bytes:
        nonlocal active, peak
        async with counter_lock:
            active += 1
            peak = max(peak, active)
        try:
            await asyncio.sleep(0.03)
            return data_by_source[url]
        finally:
            async with counter_lock:
                active -= 1

    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(None, tracker, _config(), tmp_path)
    monkeypatch.setattr(service, "_download_remote_image", fake_download)

    names = await service.archive_sources(sources)

    assert peak <= 3
    assert [(service.gallery_dir / name).read_bytes() for name in names] == [
        data_by_source[source] for source in sources
    ]


@pytest.mark.asyncio
async def test_concurrent_archives_merge_same_job_record(tmp_path, monkeypatch) -> None:
    sources = [
        "https://example.test/a.png",
        "https://example.test/b.png",
        "https://example.test/c.png",
    ]
    data_by_source = {
        source: _png(tmp_path / f"{index}.png", index).read_bytes()
        for index, source in enumerate(sources)
    }

    async def fake_download(url: str, *, candidate_id=None) -> bytes:
        await asyncio.sleep(0.03 if url.endswith("b.png") else 0.01)
        return data_by_source[url]

    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(None, tracker, _config(), tmp_path)
    monkeypatch.setattr(service, "_download_remote_image", fake_download)
    job = await tracker.begin(source="webui", prompt="draw", params={}, requester={})

    first = await service.archive_sources(
        [sources[0]],
        candidate_ids={sources[0]: "candidate-a-old"},
        job_id=job["job_id"],
    )
    results = await asyncio.gather(
        service.archive_sources(
            sources[:2],
            candidate_ids={sources[0]: "candidate-a-new", sources[1]: "candidate-b"},
            job_id=job["job_id"],
        ),
        service.archive_sources(
            [sources[2]],
            candidate_ids={sources[2]: "candidate-c"},
            job_id=job["job_id"],
        ),
    )

    record = tracker.get(job["job_id"])
    assert record is not None
    assert set(first + results[0] + results[1]) == set(record["images"])
    entries = {item["url"]: item for item in record["source_images"]}
    assert entries[sources[0]] == {
        "url": sources[0],
        "image": results[0][0],
        "candidate_id": "candidate-a-new",
    }
    assert entries[sources[1]]["image"] == results[0][1]
    assert entries[sources[1]]["candidate_id"] == "candidate-b"
    assert entries[sources[2]]["image"] == results[1][0]
    assert entries[sources[2]]["candidate_id"] == "candidate-c"


@pytest.mark.asyncio
async def test_archive_failure_keeps_existing_image_and_candidate_id(
    tmp_path, monkeypatch
) -> None:
    source = "https://example.test/existing.png"
    missing = "https://example.test/missing.png"
    data = _png(tmp_path / "source.png").read_bytes()
    should_fail = False

    async def fake_download(url: str, *, candidate_id=None) -> bytes:
        if should_fail:
            raise RuntimeError("download failed")
        return data

    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(None, tracker, _config(), tmp_path)
    monkeypatch.setattr(service, "_download_remote_image", fake_download)
    job = await tracker.begin(source="webui", prompt="draw", params={}, requester={})

    first = await service.archive_sources(
        [source], candidate_ids={source: "candidate-first"}, job_id=job["job_id"]
    )
    should_fail = True
    assert (
        await service.archive_sources(
            [source, missing],
            candidate_ids={source: "candidate-second", missing: "candidate-missing"},
            job_id=job["job_id"],
        )
        == []
    )

    record = tracker.get(job["job_id"])
    assert record is not None
    entries = {item["url"]: item for item in record["source_images"]}
    assert entries[source]["image"] == first[0]
    assert entries[source]["candidate_id"] == "candidate-first"
    assert entries[missing] == {
        "url": missing,
        "image": None,
        "candidate_id": "candidate-missing",
    }


@pytest.mark.asyncio
async def test_archive_updates_redacted_source_entry_on_retry(
    tmp_path, monkeypatch
) -> None:
    source1 = "https://example.test/signed.png?token=first"
    source2 = "https://example.test/signed.png?token=second"
    clean_key = "https://example.test/signed.png"
    assert GenerationTracker.clean_source_urls([source1]) == [clean_key]

    data = _png(tmp_path / "ok.png").read_bytes()
    should_fail = True

    async def fake_download(url: str, *, candidate_id=None) -> bytes:
        if should_fail:
            raise RuntimeError("download failed")
        return data

    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(None, tracker, _config(), tmp_path)
    monkeypatch.setattr(service, "_download_remote_image", fake_download)

    try:
        job = await tracker.begin(
            source="command", prompt="draw", params={}, requester={}
        )
        job_id = job["job_id"]

        first_names = await service.archive_sources(
            [source1], candidate_ids={source1: "cand-fail"}, job_id=job_id
        )
        assert first_names == []
        record = tracker.get(job_id)
        assert record is not None
        matching = [
            item for item in record["source_images"] if item["url"] == clean_key
        ]
        assert len(matching) == 1
        assert matching[0]["image"] is None

        should_fail = False
        second_names = await service.archive_sources(
            [source2], candidate_ids={source2: "cand-retry"}, job_id=job_id
        )
        assert len(second_names) == 1
        record = tracker.get(job_id)
        assert record is not None
        assert second_names[0] in record["images"]
        matching = [
            item for item in record["source_images"] if item["url"] == clean_key
        ]
        assert len(matching) == 1
        assert matching[0]["image"] == second_names[0]
        assert matching[0]["candidate_id"] == "cand-retry"

        third_names = await service.archive_sources(
            [source1], candidate_ids={source1: "cand-third"}, job_id=job_id
        )
        assert len(third_names) == 1
        record = tracker.get(job_id)
        assert record is not None
        matching = [
            item for item in record["source_images"] if item["url"] == clean_key
        ]
        assert len(matching) == 1
        assert matching[0]["image"] == third_names[0]
        assert matching[0]["candidate_id"] == "cand-third"
    finally:
        await tracker.close()


@pytest.mark.asyncio
async def test_archive_batch_same_redacted_url_keeps_both_images_in_record(
    tmp_path, monkeypatch
) -> None:
    source_a = "https://example.test/dup.png?token=A"
    source_b = "https://example.test/dup.png?token=B"
    clean_key = "https://example.test/dup.png"
    data_by_source = {
        source_a: _png(tmp_path / "a.png", 1).read_bytes(),
        source_b: _png(tmp_path / "a2.png", 2).read_bytes(),
    }

    async def fake_download(url: str, *, candidate_id=None) -> bytes:
        return data_by_source[url]

    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(None, tracker, _config(), tmp_path)
    monkeypatch.setattr(service, "_download_remote_image", fake_download)

    try:
        job = await tracker.begin(
            source="command", prompt="draw", params={}, requester={}
        )
        names = await service.archive_sources(
            [source_a, source_b],
            candidate_ids={source_a: "ca", source_b: "cb"},
            job_id=job["job_id"],
        )
        assert len(names) == 2
        record = tracker.get(job["job_id"])
        assert record is not None
        assert set(names) <= set(record["images"])
        matching = [
            item for item in record["source_images"] if item["url"] == clean_key
        ]
        assert len(matching) == 1
    finally:
        await tracker.close()


@pytest.mark.asyncio
async def test_archive_download_cancellation_leaves_gallery_unchanged(
    tmp_path, monkeypatch
) -> None:
    started = asyncio.Event()

    async def fake_download(url: str, *, candidate_id=None) -> bytes:
        started.set()
        await asyncio.Event().wait()
        return b"unused"

    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(None, tracker, _config(), tmp_path)
    service.gallery_dir.mkdir()
    existing = _png(service.gallery_dir / "existing.png")
    before = sorted(path.name for path in service.gallery_dir.iterdir())
    monkeypatch.setattr(service, "_download_remote_image", fake_download)

    task = asyncio.create_task(
        service.archive_sources(["https://example.test/blocked.png"])
    )
    await asyncio.wait_for(started.wait(), timeout=0.5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert existing.is_file()
    assert sorted(path.name for path in service.gallery_dir.iterdir()) == before


@pytest.mark.asyncio
async def test_archive_write_cancellation_removes_uncommitted_file(
    tmp_path, monkeypatch
) -> None:
    write_started = threading.Event()
    release_write = threading.Event()
    data = _png(tmp_path / "source.png").read_bytes()

    async def fake_download(url: str, *, candidate_id=None) -> bytes:
        return data

    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(None, tracker, _config(), tmp_path)
    service.gallery_dir.mkdir()
    existing = _png(service.gallery_dir / "existing.png")
    before = sorted(path.name for path in service.gallery_dir.iterdir())
    original_write = service._write_atomic

    def slow_write(path, payload) -> None:
        write_started.set()
        release_write.wait(2)
        original_write(path, payload)

    monkeypatch.setattr(service, "_download_remote_image", fake_download)
    monkeypatch.setattr(service, "_write_atomic", slow_write)
    task = asyncio.create_task(
        service.archive_sources(["https://example.test/slow.png"])
    )
    assert await asyncio.to_thread(write_started.wait, 1)
    task.cancel()
    release_write.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)

    assert existing.is_file()
    assert sorted(path.name for path in service.gallery_dir.iterdir()) == before


@pytest.mark.asyncio
async def test_archive_write_double_cancel_leaves_no_orphan_files(
    tmp_path, monkeypatch
) -> None:
    src = _png(tmp_path / "src.png")
    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(None, tracker, _config(), tmp_path)
    active = 0
    max_active = 0
    active_lock = threading.Lock()
    entered = threading.Event()
    thread_finished = threading.Event()
    original_write = service._write_atomic

    def tracked_write(path, data) -> None:
        nonlocal active, max_active
        with active_lock:
            active += 1
            max_active = max(max_active, active)
        entered.set()
        try:
            time.sleep(0.15)
            original_write(path, data)
        finally:
            with active_lock:
                active -= 1
            thread_finished.set()

    monkeypatch.setattr(service, "_write_atomic", tracked_write)
    task = None
    try:
        job = await tracker.begin(
            source="command", prompt="draw", params={}, requester={}
        )
        task = asyncio.create_task(
            service.archive_sources([str(src)], job_id=job["job_id"])
        )
        assert await asyncio.wait_for(asyncio.to_thread(entered.wait), timeout=2.0)
        task.cancel()
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert thread_finished.is_set()
        await asyncio.to_thread(thread_finished.wait, 1.0)
        assert list(service.gallery_dir.iterdir()) == []
        assert max_active == 1
        record = tracker.get(job["job_id"])
        assert record is not None
        assert record["images"] == []
    finally:
        if task is not None and not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        if not thread_finished.is_set():
            await asyncio.to_thread(thread_finished.wait, 1.0)
        await tracker.close()


@pytest.mark.asyncio
async def test_archive_second_cancel_preserves_recorded_files(tmp_path, monkeypatch):
    data = _png(tmp_path / "source.png").read_bytes()
    entered_save = threading.Event()
    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(None, tracker, _config(), tmp_path)
    job = await tracker.begin(source="webui", prompt="draw", params={}, requester={})
    original_save = tracker._save_sync

    def slow_save():
        entered_save.set()
        time.sleep(0.15)
        original_save()

    async def fake_download(url: str, *, candidate_id=None) -> bytes:
        return data

    monkeypatch.setattr(tracker, "_save_sync", slow_save)
    monkeypatch.setattr(service, "_download_remote_image", fake_download)
    task = asyncio.create_task(
        service.archive_images(
            ["https://example.test/a.png"], None, job_id=job["job_id"]
        )
    )

    try:
        assert await asyncio.wait_for(asyncio.to_thread(entered_save.wait), timeout=2.0)
        task.cancel()
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2.0)

        record = tracker.get(job["job_id"])
        assert record is not None
        assert len(record["images"]) >= 1
        assert all((service.gallery_dir / name).is_file() for name in record["images"])
        files = {
            path.name
            for path in service.gallery_dir.iterdir()
            if path.is_file() and not path.name.startswith(".")
        }
        assert files == set(record["images"])
    finally:
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        await tracker.close()


@pytest.mark.asyncio
async def test_archive_quota_failure_rolls_back_new_files_only(tmp_path) -> None:
    source = _png(tmp_path / "source.png")
    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(
        None,
        tracker,
        _config(webui_gallery_max_size_mb=source.stat().st_size / 1024**2 * 0.5),
        tmp_path,
    )
    service.gallery_dir.mkdir()
    old = _png(service.gallery_dir / "old.png")
    job = await tracker.begin(source="webui", prompt="draw", params={}, requester={})
    await tracker.update(job["job_id"], images=[old.name])

    with pytest.raises(StudioServiceError) as error:
        await service.archive_sources([str(source)], job_id=job["job_id"])

    assert error.value.status_code == 507
    assert old.is_file()
    assert [path.name for path in service.gallery_dir.iterdir()] == [old.name]
    assert tracker.get(job["job_id"])["images"] == [old.name]


@pytest.mark.asyncio
async def test_archive_keeps_files_without_or_with_missing_job_record(
    tmp_path, monkeypatch
) -> None:
    data = _png(tmp_path / "source.png").read_bytes()

    async def fake_download(url: str, *, candidate_id=None) -> bytes:
        return data

    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(None, tracker, _config(), tmp_path)
    monkeypatch.setattr(service, "_download_remote_image", fake_download)

    without_job = await service.archive_sources(["https://example.test/no-job.png"])
    missing_job = await service.archive_sources(
        ["https://example.test/missing-job.png"], job_id="job-does-not-exist"
    )

    assert all((service.gallery_dir / name).is_file() for name in without_job)
    assert all((service.gallery_dir / name).is_file() for name in missing_job)
    assert tracker.get("job-does-not-exist") is None


@pytest.mark.asyncio
async def test_v2_close_interrupts_studio_jobs(tmp_path) -> None:
    started = asyncio.Event()

    class BlockingClient:
        async def generate_image(self, config, **kwargs):
            started.set()
            await asyncio.Event().wait()

    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(BlockingClient(), tracker, _config(), tmp_path)
    env = await _start_v2(service, tracker)
    try:
        accepted = await service.generate({"prompt": "draw"})
        await started.wait()

        await env.v2.close()

        assert tracker.get(accepted["job_id"])["status"] == "interrupted"
    finally:
        await service.close()
        await tracker.close()


@pytest.mark.asyncio
async def test_upload_is_chunked_and_validated(tmp_path, monkeypatch) -> None:
    path = _png(tmp_path / "upload-source.png")
    data = path.read_bytes()

    class Upload:
        def __init__(self) -> None:
            self.offset = 0
            self.read_sizes = []
            self.closed = False
            self.filename = "客户端原名-secret.png"

        async def read(self, size: int = -1) -> bytes:
            self.read_sizes.append(size)
            chunk = data[self.offset : self.offset + size]
            self.offset += len(chunk)
            return chunk

        async def close(self) -> None:
            self.closed = True

    import tl.web_studio_service as studio_module

    messages: list[str] = []
    monkeypatch.setattr(
        studio_module,
        "logger",
        SimpleNamespace(debug=messages.append, info=messages.append),
    )
    upload = Upload()
    service = WebStudioService(
        None, GenerationTracker(tmp_path, 20), _config(), tmp_path
    )

    names = await service.save_uploads([upload])

    assert len(names) == 1
    assert upload.closed is True
    assert all(size > 0 for size in upload.read_sizes)
    assert (tmp_path / "webui_uploads" / names[0]).is_file()
    joined = "\n".join(messages)
    assert "上传文件校验通过" in joined
    assert names[0] in joined
    assert "客户端原名-secret.png" not in joined
    assert f"文件数=1, 总大小={len(data)} 字节" in joined


def test_capabilities_returns_flat_candidate_models(tmp_path) -> None:
    """同 api_type 的多条候选不去重，且字段为白名单。"""
    config = _config(
        provider_candidates=[
            ProviderCandidate(
                id="google#1",
                api_type="google",
                settings={"api_keys": ["k1"], "model": "model-a"},
                supports_image_edit=True,
                model_alias="别名A",
            ),
            ProviderCandidate(
                id="google#2",
                api_type="google",
                settings={"api_keys": ["k2"], "model": "model-b"},
                supports_image_edit=True,
            ),
        ]
    )
    service = WebStudioService(None, GenerationTracker(tmp_path, 20), config, tmp_path)

    payload = service.capabilities()

    models = payload["models"]
    assert len(models) == 2
    assert {entry["model"] for entry in models} == {"model-a", "model-b"}
    assert models[0]["model_alias"] == "别名A"
    assert models[1]["model_alias"] is None
    for entry in models:
        assert set(entry) == {
            "id",
            "candidate_id",
            "max_reference_images",
            "native_max_reference_images",
            "generation_fields",
            "provider",
            "provider_display",
            "model",
            "model_alias",
            "resolutions",
            "aspect_ratios",
            "parameters",
        }
        assert "api_keys" not in str(entry)


def test_capabilities_lists_candidates_missing_from_polling(tmp_path) -> None:
    """未入轮询表的启用条目仅在工作台可见可选，聊天候选不含它。"""
    polling_candidate = ProviderCandidate(
        id="google#1",
        api_type="google",
        settings={"api_keys": ["k1"], "model": "polling-model"},
        supports_image_edit=True,
    )
    studio_only = ProviderCandidate(
        id="openai#1",
        api_type="openai",
        settings={"api_keys": ["k2"], "model": "studio-model"},
        supports_image_edit=True,
    )
    config = _config(
        provider_candidates=[polling_candidate],
        provider_candidates_all=[polling_candidate, studio_only],
    )
    service = WebStudioService(None, GenerationTracker(tmp_path, 20), config, tmp_path)

    models = service.capabilities()["models"]
    assert [entry["candidate_id"] for entry in models] == ["google#1", "openai#1"]

    normalized, warning = service.validate_payload(
        {
            "prompt": "draw",
            "provider": "openai",
            "model": "studio-model",
            "candidate_id": "openai#1",
        }
    )
    assert warning is None
    assert normalized["candidate_id"] == "openai#1"


def test_capabilities_and_validation_expose_seed(tmp_path) -> None:
    candidate = ProviderCandidate(
        id="modelscope#1",
        api_type="modelscope",
        settings={"api_keys": ["key"], "model": "Qwen/Qwen-Image"},
    )
    service = WebStudioService(
        None,
        GenerationTracker(tmp_path, 20),
        _config(provider_candidates=[candidate]),
        tmp_path,
    )

    descriptor = service.capabilities()["models"][0]["parameters"]["seed"]
    normalized, warning = service.validate_payload(
        {
            "prompt": "draw",
            "provider": "modelscope",
            "model": "Qwen/Qwen-Image",
            "seed": 42,
        }
    )

    assert descriptor == {"type": "integer"}
    assert normalized["seed"] == 42
    assert warning is None


@pytest.mark.parametrize("seed", [True, 1.5, "42", [], {}])
def test_seed_rejects_non_integer_values(tmp_path, seed) -> None:
    candidate = ProviderCandidate(
        id="modelscope#1",
        api_type="modelscope",
        settings={"api_keys": ["key"], "model": "Qwen/Qwen-Image"},
    )
    service = WebStudioService(
        None,
        GenerationTracker(tmp_path, 20),
        _config(provider_candidates=[candidate]),
        tmp_path,
    )

    with pytest.raises(StudioServiceError, match="seed 必须是整数"):
        service.validate_payload({"prompt": "draw", "seed": seed})


@pytest.mark.asyncio
async def test_generation_passes_seed_to_request_settings(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(asyncio, "to_thread", _inline_to_thread)
    path = _png(tmp_path / "seed.png")
    client = _SequenceClient([([], [str(path)], None, None)])
    candidate = ProviderCandidate(
        id="modelscope#1",
        api_type="modelscope",
        settings={"api_keys": ["key"], "model": "Qwen/Qwen-Image"},
    )
    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(
        client,
        tracker,
        _config(provider_candidates=[candidate]),
        tmp_path,
    )

    env = await _start_v2(service, tracker)
    try:
        accepted = await service.generate(
            {
                "prompt": "draw",
                "provider": "modelscope",
                "model": "Qwen/Qwen-Image",
                "seed": 42,
                "negative_prompt": "blurry",
            }
        )
        await env.v2.wait(accepted["job_id"])
        record = tracker.get(accepted["job_id"])

        assert client.seeds == [42]
        assert client.provider_settings == [{"seed": 42}]
        assert record["params"]["seed"] == 42
        assert record["params"]["negative_prompt"] == "blurry"
    finally:
        await _close_v2(env)
    restored = GenerationTracker(tmp_path, 20)
    restored_service = WebStudioService(None, restored, service.config, tmp_path)
    reused, warning = restored_service.validate_payload(
        {"reuse_job_id": accepted["job_id"]}
    )
    assert warning is None
    assert reused["seed"] == 42
    assert reused["negative_prompt"] == "blurry"
    await restored.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("supports_advanced", [False, True])
async def test_reuse_missing_route_keeps_only_supported_inherited_parameters(
    tmp_path, supports_advanced
) -> None:
    tracker = GenerationTracker(tmp_path, 20)
    record = await tracker.begin(
        source="webui",
        prompt="draw",
        requester={},
        params={
            "provider": "modelscope",
            "model": "Qwen/Qwen-Image",
            "candidate_id": "removed",
            "seed": 42,
            "negative_prompt": "blurry",
        },
    )
    await tracker.complete(
        record["job_id"], image_files=[], text_content=None, stats={}
    )
    config = _config()
    if supports_advanced:
        config.provider_candidates = [
            ProviderCandidate(
                id="replacement",
                api_type="modelscope",
                settings={"model": "Qwen/Qwen-Image", "api_keys": ["test"]},
            )
        ]
    service = WebStudioService(None, tracker, config, tmp_path)
    reused, warning = service.validate_payload({"reuse_job_id": record["job_id"]})
    assert warning == "原记录的供应商或模型已不可用，已回退默认配置"
    assert reused["candidate_id"] == config.provider_candidates[0].id
    assert reused["seed"] == (42 if supports_advanced else None)
    assert reused["negative_prompt"] == ("blurry" if supports_advanced else None)
    if not supports_advanced:
        for explicit in ({"seed": 42}, {"negative_prompt": "explicit"}):
            with pytest.raises(StudioServiceError, match="没有匹配本次请求能力"):
                service.validate_payload({"reuse_job_id": record["job_id"], **explicit})
    await tracker.close()


@pytest.mark.asyncio
async def test_gallery_image_base64_builds_and_invalidates_thumbnail_cache(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(asyncio, "to_thread", _inline_to_thread)
    gallery_dir = tmp_path / "gallery"
    gallery_dir.mkdir()
    source = gallery_dir / "wide.png"
    image = np.zeros((320, 960, 3), dtype=np.uint8)
    assert cv2.imwrite(str(source), image)
    service = WebStudioService(
        None,
        GenerationTracker(tmp_path, 20),
        _config(),
        tmp_path,
    )

    first = await service.gallery_image_base64("wide.png", thumbnail=True)
    decoded = cv2.imdecode(
        np.frombuffer(base64.b64decode(first["b64"]), dtype=np.uint8),
        cv2.IMREAD_COLOR,
    )
    cache_path = gallery_dir / ".thumbs" / "wide.png.jpg"

    assert first["mime"] == "image/jpeg"
    assert max(decoded.shape[:2]) <= 512
    assert len(first["b64"]) <= 2 * 1024 * 1024
    assert cache_path.is_file()
    assert cache_path.stat().st_mtime_ns == source.stat().st_mtime_ns

    old_mtime = source.stat().st_mtime_ns
    image[:] = 255
    assert cv2.imwrite(str(source), image)
    os.utime(source, ns=(old_mtime + 1_000_000_000, old_mtime + 1_000_000_000))
    second = await service.gallery_image_base64("wide.png", thumbnail=True)

    assert second["b64"] != first["b64"]
    assert cache_path.stat().st_mtime_ns == source.stat().st_mtime_ns


@pytest.mark.asyncio
async def test_gallery_image_base64_returns_original_bytes(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(asyncio, "to_thread", _inline_to_thread)
    gallery_dir = tmp_path / "gallery"
    gallery_dir.mkdir()
    source = _png(gallery_dir / "original.png")
    service = WebStudioService(
        None,
        GenerationTracker(tmp_path, 20),
        _config(),
        tmp_path,
    )

    payload = await service.gallery_image_base64("original.png")

    assert payload["mime"] == "image/png"
    assert payload["preview"] is False
    assert base64.b64decode(payload["b64"]) == source.read_bytes()


@pytest.mark.asyncio
async def test_gallery_image_base64_compresses_large_preview_keeps_original(
    tmp_path,
) -> None:
    gallery_dir = tmp_path / "gallery"
    gallery_dir.mkdir()
    source = gallery_dir / "large.png"
    rng = np.random.default_rng(102)
    pixels = rng.integers(0, 256, size=(1800, 2400, 3), dtype=np.uint8)
    assert cv2.imwrite(str(source), pixels)
    original = source.read_bytes()
    assert len(original) > 6 * 1024 * 1024
    service = WebStudioService(
        None, GenerationTracker(tmp_path, 20), _config(), tmp_path
    )

    payload = await service.gallery_image_base64(source.name)

    assert payload["preview"] is True
    assert payload["mime"] == "image/jpeg"
    assert len(payload["b64"]) <= 8 * 1024 * 1024
    preview = cv2.imdecode(
        np.frombuffer(base64.b64decode(payload["b64"]), dtype=np.uint8),
        cv2.IMREAD_COLOR,
    )
    assert preview.shape[:2] == (1536, 2048)
    assert service.gallery_file(source.name).read_bytes() == original
    assert sorted(path.name for path in gallery_dir.iterdir()) == [source.name]


@pytest.mark.asyncio
async def test_large_preview_rejects_undecodable_image(tmp_path) -> None:
    service = WebStudioService(
        None, GenerationTracker(tmp_path, 20), _config(), tmp_path
    )
    service.gallery_dir.mkdir()
    (service.gallery_dir / "invalid.png").write_bytes(b"x" * (6 * 1024 * 1024 + 1))
    with pytest.raises(StudioServiceError) as error:
        await service.gallery_image_base64("invalid.png")
    assert error.value.status_code == 422


def test_import_legacy_images_moves_records_and_dedupes(tmp_path) -> None:
    images_dir = tmp_path / "images"
    images_dir.mkdir()
    _png(images_dir / "gemini_advanced_image_20260101_000000_000_abc123.png")
    tracked = _png(
        images_dir / "gemini_advanced_image_20260102_000000_000_def456.png", value=1
    )
    (images_dir / "gemini_advanced_image_bad.png").write_bytes(b"not-an-image")
    (images_dir / "help_2026.png").write_bytes(b"help-cache")  # 非生成前缀不处理

    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(None, tracker, _config(), tmp_path)

    # 已归档内容：同字节已存在于 gallery，应只删除冗余副本不重复建档
    gallery_dir = tmp_path / "gallery"
    gallery_dir.mkdir()
    gallery_copy = gallery_dir / "gemini_studio_20260103_000000_ff00ee.png"
    gallery_copy.write_bytes(tracked.read_bytes())

    imported = service.import_legacy_images()

    assert imported == 1
    assert not (
        images_dir / "gemini_advanced_image_20260101_000000_000_abc123.png"
    ).exists()
    assert not tracked.exists()  # 内容重复 -> 冗余副本被移除
    assert not (images_dir / "gemini_advanced_image_bad.png").exists()  # 不可解码被删除
    assert (images_dir / "help_2026.png").exists()  # 非生成前缀保留
    remaining = list(gallery_dir.iterdir())
    assert len(remaining) == 2
    record = tracker.query_history(
        page=1, size=10, keyword="", source="", group_id="", user_id=""
    )["items"][0]
    assert record["source"] == "legacy"
    assert record["status"] == "succeeded"
    # 重复导入幂等
    assert service.import_legacy_images() == 0


def test_import_legacy_images_skips_entirely_when_history_disabled(tmp_path) -> None:
    """关闭历史记录时迁移必须整体跳过：旧图原地保留，不产生孤儿文件。"""
    images_dir = tmp_path / "images"
    images_dir.mkdir()
    legacy = _png(images_dir / "gemini_advanced_image_20260101_000000_000_abc123.png")
    bad = images_dir / "gemini_advanced_image_bad.png"
    bad.write_bytes(b"not-an-image")

    tracker = GenerationTracker(tmp_path, 20, enabled=False)
    service = WebStudioService(None, tracker, _config(), tmp_path)

    assert service.import_legacy_images() == 0

    # 旧图原地保留：未被移动、未被清理
    assert legacy.exists()
    assert bad.exists()
    # gallery 未被创建，也未写入任何记录
    assert not (tmp_path / "gallery").exists()
    assert (
        tracker.query_history(
            page=1, size=10, keyword="", source="", group_id="", user_id=""
        )["total"]
        == 0
    )


@pytest.mark.asyncio
async def test_source_urls_recorded_on_success_and_archive_failure(
    tmp_path, monkeypatch
) -> None:
    """工作台任务记录供应商源 URL；归档失败时任务失败但链接仍可追溯。"""
    png_bytes = _png(tmp_path / "src.png", 7).read_bytes()

    class UrlClient:
        async def generate_image(self, config, **kwargs):
            return ["https://cdn.example/a.png"], [], None, None

    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(UrlClient(), tracker, _config(), tmp_path)

    async def fake_download(url, *, candidate_id=None):
        return png_bytes

    monkeypatch.setattr(service, "_download_remote_image", fake_download)
    env = await _start_v2(service, tracker)
    try:
        accepted = await service.generate({"prompt": "draw"})
        await env.v2.wait(accepted["job_id"])
        record = tracker.get(accepted["job_id"])
        assert record["status"] == "succeeded"
        assert record["source_urls"] == ["https://cdn.example/a.png"]
    finally:
        await _close_v2(env)

    second_dir = tmp_path / "second"
    second_dir.mkdir()
    tracker2 = GenerationTracker(second_dir, 20)
    service2 = WebStudioService(UrlClient(), tracker2, _config(), second_dir)

    async def broken_download(url, *, candidate_id=None):
        raise TimeoutError()

    monkeypatch.setattr(service2, "_download_remote_image", broken_download)
    env2 = await _start_v2(service2, tracker2)
    try:
        accepted2 = await service2.generate({"prompt": "draw"})
        await env2.v2.wait(accepted2["job_id"])
        record2 = tracker2.get(accepted2["job_id"])
        assert record2["status"] == "failed"
        assert record2["source_urls"] == ["https://cdn.example/a.png"]
    finally:
        await _close_v2(env2)


def test_probe_rejects_unsupported_format_before_size_limit() -> None:
    """非图片在文件头就被拒，不等 20MB 上限触发。"""

    with pytest.raises(StudioServiceError, match="不支持的图片格式"):
        WebStudioService._probe_bytes(b"<html>" * 1024)


@pytest.mark.parametrize(
    ("prefix", "extension"),
    [
        (b"\x89PNG\r\n\x1a\n", "png"),
        (b"\xff\xd8\xff", "jpg"),
        (b"GIF89a", "gif"),
        (b"BM", "bmp"),
        (b"RIFF\x00\x00\x00\x00WEBP", "webp"),
    ],
)
def test_detect_extension_recognizes_supported_magic(prefix, extension) -> None:
    assert WebStudioService._detect_extension(prefix + b"padding") == extension


@pytest.mark.asyncio
async def test_download_retries_transient_http_status(tmp_path, monkeypatch):
    import tl.web_studio_service as module

    payload = _png(tmp_path / "remote.png", 4).read_bytes()
    statuses = [404, 503, 206]
    requested: list[str] = []

    class Content:
        async def iter_chunked(self, _size):
            yield payload

    class Response:
        def __init__(self, status: int) -> None:
            self.status = status
            self.content_length = len(payload) if status == 206 else None
            self.content = Content()
            self.headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    class Session:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def get(self, url, **kwargs):
            requested.append(url)
            return Response(statuses.pop(0))

    monkeypatch.setattr(module.aiohttp, "ClientSession", Session)
    monkeypatch.setattr(module, "_REMOTE_IMAGE_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    service = WebStudioService(
        None, GenerationTracker(tmp_path, 20), _config(), tmp_path
    )

    assert (
        await service._download_remote_image(
            "https://example.test/v1/files/image?id=image-1"
        )
        == payload
    )
    assert requested == ["https://example.test/v1/files/image?id=image-1"] * 3


@pytest.mark.asyncio
async def test_download_total_deadline_covers_redirects(tmp_path, monkeypatch):
    import tl.web_studio_service as module

    payload = _png(tmp_path / "remote.png", 5).read_bytes()
    statuses = [503, 302, 302, 302, 206]
    requested: list[str] = []

    class Content:
        async def iter_chunked(self, _size):
            yield payload

    class Response:
        def __init__(self, status: int) -> None:
            self.status = status
            self.content_length = len(payload) if status == 206 else None
            self.content = Content()
            self.headers = (
                {"Location": "https://example.test/v1/files/next?id=image-1"}
                if status == 302
                else {}
            )

        async def __aenter__(self):
            await asyncio.sleep(0.02)
            return self

        async def __aexit__(self, *args):
            pass

    class Session:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def get(self, url, **kwargs):
            requested.append(url)
            return Response(statuses.pop(0))

    monkeypatch.setattr(module.aiohttp, "ClientSession", Session)
    monkeypatch.setattr(module, "_REMOTE_IMAGE_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(module, "_REMOTE_IMAGE_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    config = _config()
    config.provider_candidates[0] = replace(
        config.provider_candidates[0],
        settings={
            "api_keys": ["key"],
            "model": "image-model",
            "download_attempt_timeout": 0.03,
            "download_total_timeout": 0.03,
        },
    )
    service = WebStudioService(None, GenerationTracker(tmp_path, 20), config, tmp_path)

    with pytest.raises(StudioServiceError, match="总超时"):
        await service._download_remote_image(
            "https://example.test/v1/files/image?id=image-1",
            candidate_id="google#1",
        )
    assert len(requested) < 5


@pytest.mark.asyncio
async def test_download_stops_early_on_unsupported_format(tmp_path, monkeypatch):
    """下载循环在首个分块后就拒绝，不再读满整个响应体。"""

    import tl.web_studio_service as module

    chunks_seen = []

    class Content:
        async def iter_chunked(self, _size):
            for _ in range(8):  # 8MB 垃圾，远超探测阈值但低于 20MB 上限
                chunks_seen.append(1)
                yield b"<html>" * (1024 * 1024 // 6)

    class Response:
        status = 200
        content_length = None
        content = Content()

        def raise_for_status(self):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    class Session:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def get(self, url, **kwargs):
            return Response()

    monkeypatch.setattr(module.aiohttp, "ClientSession", Session)
    service = WebStudioService(
        None, GenerationTracker(tmp_path, 20), _config(), tmp_path
    )
    with pytest.raises(StudioServiceError, match="不支持的图片格式"):
        await service._download_remote_image("https://example.test/junk.html")
    # 只取了首个 1MB 分块就中止，未读完 8MB。
    assert len(chunks_seen) == 1


@pytest.mark.asyncio
async def test_archive_protects_new_files_until_tracker_completion(tmp_path):
    tracker = GenerationTracker(tmp_path, 20)
    path = _png(tmp_path / "input.png")
    size = path.stat().st_size
    service = WebStudioService(
        None, tracker, _config(webui_gallery_max_size_mb=size / 1024**2), tmp_path
    )
    service.gallery_dir.mkdir()
    old = _png(service.gallery_dir / "old.png")
    os.utime(old, (1, 1))
    job = await tracker.begin(source="webui", prompt="draw", params={}, requester={})
    names = await service.archive_images([], [str(path)], job_id=job["job_id"])
    await service.enforce_gallery_quota()
    assert names
    assert all(service.gallery_file(name).exists() for name in names)
    assert tracker.get(job["job_id"])["images"] == names
    assert not old.exists()


@pytest.mark.asyncio
async def test_gallery_quota_counts_and_removes_thumbnails(tmp_path):
    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(None, tracker, _config(), tmp_path)
    service.gallery_dir.mkdir()
    source = _png(service.gallery_dir / "old.png")
    await service.gallery_image_base64(source.name, thumbnail=True)
    cache = service.gallery_dir / ".thumbs" / "old.png.jpg"
    assert cache.is_file()
    service.config.webui_gallery_max_size_mb = source.stat().st_size / 1024**2
    await service.enforce_gallery_quota()
    assert source.is_file()
    assert not cache.exists()


@pytest.mark.asyncio
async def test_deleting_job_removes_thumbnail(tmp_path):
    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(None, tracker, _config(), tmp_path)
    service.gallery_dir.mkdir()
    source = _png(service.gallery_dir / "delete.png")
    await service.gallery_image_base64(source.name, thumbnail=True)
    job = await tracker.begin(source="webui", prompt="draw", params={}, requester={})
    await tracker.complete(
        job["job_id"], image_files=[source.name], text_content=None, stats={}
    )
    await tracker.delete([job["job_id"]])
    assert not source.exists()
    assert not (service.gallery_dir / ".thumbs" / "delete.png.jpg").exists()


@pytest.mark.asyncio
async def test_history_disabled_keeps_live_updates_without_disk_io(tmp_path):
    tracker = GenerationTracker(tmp_path, 20, enabled=False)
    queue = tracker.subscribe()
    job = await tracker.begin(source="webui", prompt="draw", params={}, requester={})
    await tracker.update(job["job_id"], generated_images=1)
    await tracker.complete(
        job["job_id"], image_files=["one.png"], text_content=None, stats={}
    )
    assert [queue.get_nowait()["data"]["status"] for _ in range(3)] == [
        "running",
        "running",
        "succeeded",
    ]
    assert tracker.active_and_recent()[0]["generated_images"] == 1
    await tracker.close()
    assert not tracker.path.exists()


@pytest.mark.asyncio
async def test_upload_rejects_large_dimensions_before_decoding(tmp_path, monkeypatch):
    import tl.web_studio_service as module

    data = bytearray(_png(tmp_path / "large.png").read_bytes())
    data[16:24] = struct.pack(">II", 8001, 1)
    data[29:33] = struct.pack(">I", zlib.crc32(data[12:29]))

    def fail_decode(*args):
        pytest.fail("oversized image reached pixel decoder")

    monkeypatch.setattr(module.cv2, "imdecode", fail_decode)
    with pytest.raises(StudioServiceError, match="8000"):
        WebStudioService._validate_image_bytes(bytes(data))


@pytest.mark.parametrize(
    ("api_type", "model", "configured", "expected"),
    [
        ("google", "gemini", 30, 14),
        ("gemini_interactions", "gemini", 30, 14),
        ("openai", "model", 20, 6),
        ("xai", "grok-imagine-image", 10, 5),
        ("xai", "grok-imagine-image", 2, 2),
        ("doubao", "doubao-seedream-4-0", 20, 14),
        ("doubao", "doubao-seedream-5-0-pro", 20, 10),
        ("minimax", "image-01", 20, 1),
        ("openai_images", "gpt-image-1.5", 20, 16),
        ("openai_images", "gpt-image-1.5", 7, 7),
        ("dashscope", "qwen-image-3.0", 9, 3),
        ("dashscope", "qwen-image-edit-plus", 12, 9),
        ("sensenova", "sensenova-u1.6-lite", 10, 5),
        ("modelscope", "Qwen/Qwen-Image-Edit", 2, 2),
        ("siliconflow", "Qwen/Qwen-Image-Edit", 10, 1),
        ("siliconflow", "Qwen/Qwen-Image-Edit-2509", 10, 3),
        ("siliconflow", "Kwai-Kolors/Kolors", 10, 1),
        ("google", "gemini", 0, 0),
    ],
)
def test_reference_limits_match_provider_truncation(
    api_type, model, configured, expected
):
    candidate = ProviderCandidate(
        id="candidate",
        api_type=api_type,
        settings={
            get_provider_spec(api_type).model_field: model,
            "max_reference_images": configured,
        },
        supports_image_edit=True,
    )
    assert candidate_reference_limit(candidate) == expected
    assert candidate_reference_limit(replace(candidate, supports_image_edit=False)) == 0


@pytest.mark.asyncio
async def test_quota_cannot_evict_running_group_or_keep_oversized_batch(tmp_path):
    tracker = GenerationTracker(tmp_path, 20)
    path = _png(tmp_path / "input.png")
    service = WebStudioService(
        None,
        tracker,
        _config(webui_gallery_max_size_mb=path.stat().st_size / 1024**2),
        tmp_path,
    )
    parent = await tracker.begin(
        source="webui", prompt="parent", params={}, requester={}
    )
    child = await tracker.begin(
        source="webui",
        prompt="child",
        params={},
        requester={},
        parent_job_id=parent["job_id"],
    )
    names = await service.archive_images([], [str(path)], job_id=child["job_id"])
    await tracker.complete(
        child["job_id"], image_files=names, text_content=None, stats={}
    )
    with pytest.raises(StudioServiceError) as error:
        await service.archive_images([], [str(path)])
    assert error.value.status_code == 507
    assert [file.name for file in service.gallery_dir.iterdir()] == names


@pytest.mark.asyncio
async def test_orphan_thumbnail_cleanup_and_cache_symlink_rejection(tmp_path):
    service = WebStudioService(
        None, GenerationTracker(tmp_path, 20), _config(), tmp_path
    )
    cache = service.gallery_dir / ".thumbs"
    cache.mkdir(parents=True)
    orphan = cache / "missing.png.jpg"
    orphan.write_bytes(b"old-cache")
    await service.enforce_gallery_quota()
    assert not orphan.exists()
    source = _png(service.gallery_dir / "source.png")
    external = tmp_path / "private.txt"
    external.write_text("sensitive")
    (cache / "source.png.jpg").symlink_to(external)
    with pytest.raises(StudioServiceError):
        await service.gallery_image_base64(source.name, thumbnail=True)
    assert external.read_text() == "sensitive"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "candidate_proxy", ["http://candidate-proxy:8080", "socks5://candidate-proxy:1080"]
)
async def test_proxy_for_archived_result_uses_successful_candidate(
    tmp_path, monkeypatch, candidate_proxy
):
    from aiohttp_socks import ProxyConnector

    import tl.web_studio_service as module

    content = _png(tmp_path / "input.png").read_bytes()
    observed = []
    connectors = []
    connector = object()
    monkeypatch.setattr(ProxyConnector, "from_url", lambda proxy: connector)

    class Response:
        status = 200
        content_length = None
        content = SimpleNamespace()

        def raise_for_status(self):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    async def chunks(size):
        yield content

    Response.content.iter_chunked = chunks

    class Session:
        def __init__(self, **kwargs):
            connectors.append(kwargs["connector"])

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def get(self, url, **kwargs):
            observed.append(kwargs["proxy"])
            return Response()

    monkeypatch.setattr(module.aiohttp, "ClientSession", Session)
    config = _config(
        provider_candidates=[
            ProviderCandidate(
                id="chosen",
                api_type="google",
                settings={"proxy": candidate_proxy},
            )
        ]
    )
    service = WebStudioService(
        SimpleNamespace(_default_proxy="http://default-proxy:8080"),
        GenerationTracker(tmp_path, 20),
        config,
        tmp_path,
    )
    assert (
        await service._download_remote_image(
            "https://example.test/img", candidate_id="chosen"
        )
        == content
    )
    assert observed == [
        None if candidate_proxy.startswith("socks") else candidate_proxy
    ]
    assert connectors == [connector if candidate_proxy.startswith("socks") else None]
    await service._download_remote_image("https://example.test/img")
    assert observed[-1] == "http://default-proxy:8080"


@pytest.mark.asyncio
async def test_studio_pins_duplicate_candidate_through_runtime(tmp_path, monkeypatch):
    from tl.tl_api import GeminiAPIClient

    candidates = [
        ProviderCandidate(
            id=f"google#{index}",
            api_type="google",
            settings={
                "api_keys": [f"key-{index}"],
                "model": "same",
                "max_reference_images": index,
            },
            supports_image_edit=True,
        )
        for index in (1, 2)
    ]
    client = GeminiAPIClient(api_keys=["key"])
    client.provider_candidates = candidates
    path = _png(tmp_path / "result.png")
    seen = []

    async def generate(config, **kwargs):
        seen.append(config.candidate_id)
        return [], [str(path)], None, None

    monkeypatch.setattr(client, "_generate_image_single", generate)
    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(
        client, tracker, _config(provider_candidates=candidates), tmp_path
    )
    payload = {
        "prompt": "draw",
        "provider": "google",
        "model": "same",
        "candidate_id": "google#2",
    }
    env = await _start_v2(service, tracker)
    try:
        accepted = await service.generate(payload)
        await env.v2.wait(accepted["job_id"])
    finally:
        await _close_v2(env)
    assert seen == ["google#2"]
    assert tracker.get(accepted["job_id"])["params"]["candidate_id"] == "google#2"
    with pytest.raises(StudioServiceError):
        service.validate_payload({**payload, "candidate_id": "missing"})
    service.upload_dir.mkdir()
    _png(service.upload_dir / "ref.png")
    with pytest.raises(StudioServiceError, match="参考图片"):
        service.validate_payload(
            {
                **payload,
                "candidate_id": "google#1",
                "upload_names": ["ref.png", "ref.png"],
            }
        )


@pytest.mark.asyncio
async def test_upload_quota_serializes_concurrent_writes(tmp_path, monkeypatch):
    import tl.web_studio_service as module

    data = _png(tmp_path / "input.png").read_bytes()
    service = WebStudioService(
        None, GenerationTracker(tmp_path, 20), _config(), tmp_path
    )
    monkeypatch.setattr(module, "_UPLOAD_QUOTA_BYTES", len(data))
    entered = asyncio.Event()
    release = asyncio.Event()

    class Upload:
        def __init__(self, block=False):
            self.sent = False
            self.block = block
            self.closed = False

        async def read(self, size):
            if self.sent:
                return b""
            self.sent = True
            if self.block:
                entered.set()
                await release.wait()
            return data

        async def close(self):
            self.closed = True

    first, second = Upload(True), Upload()
    task1 = asyncio.create_task(service.save_uploads([first]))
    await entered.wait()
    task2 = asyncio.create_task(service.save_uploads([second]))
    await asyncio.sleep(0)
    assert not second.sent
    release.set()
    names1, names2 = await asyncio.gather(task1, task2)
    assert first.closed and second.closed
    assert not (service.upload_dir / names1[0]).exists()
    assert (service.upload_dir / names2[0]).is_file()


@pytest.mark.asyncio
async def test_shutdown_interrupts_job_during_archival(tmp_path, monkeypatch):
    path = _png(tmp_path / "result.png")
    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(
        _SequenceClient([([], [str(path)], None, None)]), tracker, _config(), tmp_path
    )
    started = asyncio.Event()

    async def archive(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(service, "archive_sources", archive)
    env = await _start_v2(service, tracker)
    try:
        accepted = await service.generate({"prompt": "draw"})
        await started.wait()
        await env.v2.close()
        assert tracker.get(accepted["job_id"])["status"] == "interrupted"
    finally:
        await service.close()
        await tracker.close()
