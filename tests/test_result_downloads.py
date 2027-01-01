"""通过本地 HTTP 服务验证生成图下载和画廊归档。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image

from tl.core.requests import GenerationRequest
from tl.core.stack import build_generation_stack
from tl.core.states import JobState
from tl.download_settings import resolve_download_timeouts
from tl.generation_tracker import GenerationTracker, record_generation_success
from tl.plugin_config import PluginConfig, ProviderCandidate
from tl.reference_library import ReferenceLibrary
from tl.tl_api import GeminiAPIClient
from tl.v2_tracking import TrackerProjection
from tl.web_studio_service import StudioServiceError, WebStudioService


def _load_real_tl_utils():
    source = Path(__file__).resolve().parents[1] / "tl" / "tl_utils.py"
    spec = importlib.util.spec_from_file_location("tl._download_utils", source)
    utils = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(utils)
    return utils


def _make_blue_png() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (8, 8), "blue").save(buf, "PNG")
    return buf.getvalue()


_REAL_TL_UTILS = _load_real_tl_utils()
_BLUE_PNG_BYTES = _make_blue_png()


@pytest.fixture
def image_save_dir(tmp_path, monkeypatch):
    # conftest 替换了 tl_utils，这里用真实的图片保存函数写入测试目录。
    monkeypatch.setattr(_REAL_TL_UTILS, "get_plugin_data_dir", lambda: tmp_path)
    monkeypatch.setattr("tl.tl_api.save_image_stream", _REAL_TL_UTILS.save_image_stream)
    return tmp_path / "images"


@pytest_asyncio.fixture
async def downloads(tmp_path, monkeypatch, image_save_dir):
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(key, raising=False)

    calls = []
    timeouts = []
    get = aiohttp.ClientSession.get

    def record_timeout(session, url, **kwargs):
        name = str(url).split("?")[0].rsplit("/", 1)[-1]
        timeouts.append((name, kwargs["timeout"].total))
        return get(session, url, **kwargs)

    monkeypatch.setattr(aiohttp.ClientSession, "get", record_timeout)

    async def generate(request):
        name = request.match_info["name"]
        prompt = (await request.json())["prompt"]
        calls.append(name)
        if name == "a" and prompt == "fill" and calls.count("a") > 1:
            return web.json_response({"error": {"message": "quota"}}, status=403)
        files = [f"/{name}.png?signature=fixture"]
        if prompt == "fill":
            files.append(f"/public-{name}.png")
            if name == "b":
                files.insert(0, "/public-a.png")
        return web.json_response(
            {"data": [{"url": str(server.make_url(path))} for path in files]}
        )

    first_request = True

    async def download(request):
        nonlocal first_request
        if request.path == "/retry.png" and first_request:
            first_request = False
            return web.Response(status=403)
        if request.path == "/slow.png":
            await asyncio.sleep(0.15)
        if request.path == "/invalid.png":
            return web.Response(body=b"not-an-image", content_type="text/plain")
        return web.Response(body=_BLUE_PNG_BYTES, content_type="image/png")

    app = web.Application()
    app.router.add_post("/{name}/v1/images/generations", generate)
    app.router.add_get("/{file}", download)
    app.router.add_get("/temp/image/{file}", download)
    async with TestServer(app) as server:
        candidates = [
            ProviderCandidate(
                id=name,
                api_type="openai_images",
                settings={
                    "api_base": str(server.make_url(f"/{name}")),
                    "api_keys": ["local-fixture"],
                    "model": "gpt-image-1",
                    "download_attempt_timeout": attempt,
                    "download_total_timeout": total,
                },
            )
            for name, attempt, total in [("a", 2, 8), ("b", 8, 3), ("slow", 5, 0.05)]
        ]
        config = PluginConfig(
            provider_candidates=candidates[:2], provider_candidates_all=candidates
        )
        client = GeminiAPIClient(["local-fixture"])
        client.set_provider_candidates(config.provider_candidates, candidates)
        tracker = GenerationTracker(tmp_path, 20)
        studio = WebStudioService(client, tracker, config, tmp_path)
        service_holder: list[object] = []

        def get_service():
            if not service_holder:
                service_holder.append(
                    build_generation_stack(
                        client,
                        [{"provider": "legacy", "model": "auto"}],
                        tmp_path / "store",
                        observers=[TrackerProjection(tracker, studio.archive_images)],
                    )
                )
            return service_holder[0]

        try:
            yield get_service, tracker, studio, calls, timeouts
        finally:
            if service_holder:
                await service_holder[0].close()
            await tracker.close()
            await client.close()


@pytest.mark.asyncio
async def test_fill_downloads_http_images_before_archiving(downloads, tmp_path):
    get_service, tracker, studio, calls, timeouts = downloads
    service = get_service()
    handle = await service.submit(
        GenerationRequest(
            prompt="fill",
            source="plugin",
            image_count=4,
            metadata={"fill_image_count": True, "max_attempts_per_key": 1},
        )
    )
    job = await service.wait(handle.job_id)
    assert job.state is JobState.SUCCEEDED
    assert calls == ["a", "a", "b"]
    record = tracker.get(handle.job_id)
    assert len(record["images"]) == 4
    assert record["source_urls"] == []
    assert record["source_images"] == []
    assert record["stats"]["candidate_id"] == "b"
    assert all((tmp_path / "gallery" / name).is_file() for name in record["images"])
    assert "signature=" not in json.dumps(record)
    assert "signature=" not in json.dumps(job.result.to_storage_dict())
    assert [name for name, _ in timeouts] == [
        "a.png",
        "public-a.png",
        "public-a.png",
        "b.png",
        "public-b.png",
    ]
    assert [timeout for _, timeout in timeouts] == pytest.approx(
        [2, 2, 3, 3, 3], abs=0.1
    )
    timeouts.clear()
    with pytest.raises(StudioServiceError, match="没有可重新归档的公网图片地址"):
        await studio.rearchive_history(handle.job_id)
    assert timeouts == []
    assert calls == ["a", "a", "b"]


@pytest.mark.asyncio
async def test_concurrent_signed_downloads_honor_studio_selection(downloads):
    get_service, tracker, studio, calls, timeouts = downloads
    service = get_service()

    async def run(name):
        handle = await service.submit(
            GenerationRequest(
                prompt="single",
                source="webui",
                metadata={
                    "requested_candidate_id": name,
                    "route_all_candidates": True,
                    "require_images": True,
                },
            )
        )
        return await service.wait(handle.job_id)

    slow, fast = await asyncio.gather(run("slow"), run("a"))
    assert sorted(calls) == ["a", "slow"]
    assert slow.state is JobState.FAILED
    assert fast.state is JobState.SUCCEEDED
    assert len(tracker.get(fast.job_id)["images"]) == 1
    assert not tracker.get(slow.job_id)["source_urls"]
    assert dict(timeouts)["slow.png"] == pytest.approx(0.05, abs=0.01)


@pytest.mark.asyncio
async def test_rearchive_overwrites_existing_images_and_adds_missing_images(
    downloads, tmp_path
):
    _service, tracker, studio, _calls, _timeouts = downloads
    base_url = str(studio.config.provider_candidates_all[0].settings["api_base"])
    base_url = base_url.rsplit("/a", 1)[0]
    existing_name = "existing.png"
    existing_path = tmp_path / "gallery" / existing_name
    existing_path.parent.mkdir(parents=True, exist_ok=True)
    existing_path.write_bytes(b"old-image")

    record = await tracker.begin(
        source="plugin",
        prompt="rearchive",
        params={},
        requester={},
    )
    await tracker.complete(
        record["job_id"],
        image_files=[existing_name],
        text_content=None,
        stats={},
        source_urls=[f"{base_url}/a.png", f"{base_url}/public-b.png"],
        source_images=[
            {"url": f"{base_url}/a.png", "image": existing_name, "candidate_id": "a"}
        ],
    )

    result = await studio.rearchive_history(record["job_id"])

    updated = tracker.get(record["job_id"])
    assert result["replaced"] == 1
    assert result["added"] == 1
    assert result["failed"] == []
    assert updated["images"][0] == existing_name
    assert len(updated["images"]) == 2
    assert existing_path.read_bytes() != b"old-image"
    assert all((tmp_path / "gallery" / name).is_file() for name in updated["images"])


@pytest.mark.asyncio
async def test_rearchive_keeps_existing_image_when_redownload_fails(
    downloads, tmp_path
):
    _service, tracker, studio, _calls, _timeouts = downloads
    base_url = str(studio.config.provider_candidates_all[0].settings["api_base"])
    base_url = base_url.rsplit("/a", 1)[0]
    existing_name = "kept.png"
    existing_path = tmp_path / "gallery" / existing_name
    existing_path.parent.mkdir(parents=True, exist_ok=True)
    existing_path.write_bytes(b"keep-me")

    record = await tracker.begin(
        source="plugin",
        prompt="rearchive-failure",
        params={},
        requester={},
    )
    await tracker.complete(
        record["job_id"],
        image_files=[existing_name],
        text_content=None,
        stats={},
        source_urls=[f"{base_url}/invalid.png"],
        source_images=[{"url": f"{base_url}/invalid.png", "image": existing_name}],
    )

    result = await studio.rearchive_history(record["job_id"])

    assert result["replaced"] == 0
    assert result["added"] == 0
    assert len(result["failed"]) == 1
    assert existing_path.read_bytes() == b"keep-me"
    assert tracker.get(record["job_id"])["images"] == [existing_name]


@pytest.mark.asyncio
async def test_partial_archive_keeps_source_and_candidate_across_restart(
    downloads, tmp_path
):
    _, tracker, studio, _, timeouts = downloads
    base = studio.config.provider_candidates[0].settings["api_base"].removesuffix("/a")
    retry, temp, public = (
        f"{base}/{name}.png" for name in ("retry", "temp/image/t", "ok")
    )
    local = tmp_path / "local.png"
    Image.new("RGB", (8, 8), "red").save(local)
    job = await tracker.begin(
        source="webui", prompt="partial", params={"candidate_id": "slow"}, requester={}
    )
    job_id = job["job_id"]
    await record_generation_success(
        tracker,
        job_id,
        image_urls=[retry, temp, public, public],
        image_paths=[str(local)],
        text_content=None,
        stats={"candidate_id": "b"},
        archive_images_fn=studio.archive_images,
        candidate_id="b",
        candidate_ids={retry: "a"},
    )
    before = tracker.get(job_id)
    assert before["status"] == "partial_success"
    assert before["source_urls"] == [retry, public]
    temp_name, public_name, local_name = before["images"]
    gallery = studio.gallery_dir
    (gallery / temp_name).write_bytes(b"temp")
    (gallery / public_name).write_bytes(b"old")
    await tracker.close()
    restored = GenerationTracker(tmp_path, 20)
    studio = WebStudioService(None, restored, studio.config, tmp_path)
    try:
        timeouts.clear()
        result = await studio.rearchive_history(job_id)
        assert (result["added"], result["replaced"], result["failed"]) == (1, 1, [])
        assert dict(timeouts) == {
            "retry.png": pytest.approx(2, abs=0.1),
            "ok.png": pytest.approx(3, abs=0.1),
        }
        assert (gallery / temp_name).read_bytes() == b"temp"
        assert (gallery / local_name).read_bytes() == local.read_bytes()
        assert (gallery / public_name).read_bytes().startswith(b"\x89PNG")
        names = restored.get(job_id)["images"]
        assert names[:3] == before["images"] and len(names) == 4
        (gallery / public_name).unlink()
        result = await studio.rearchive_history(job_id)
        assert (result["added"], result["replaced"]) == (1, 1)
        updated = restored.get(job_id)
        assert len(updated["images"]) == 4
        assert updated["images"][1] == updated["source_images"][1]["image"]
        assert all((gallery / name).is_file() for name in updated["images"])
    finally:
        await restored.close()


@pytest.mark.asyncio
async def test_legacy_record_only_overwrites_after_binding(downloads):
    _, tracker, studio, _, timeouts = downloads
    base = studio.config.provider_candidates[0].settings["api_base"]
    record = await tracker.begin(
        source="plugin", prompt="legacy", params={"candidate_id": "slow"}, requester={}
    )
    job_id = record["job_id"]
    studio.gallery_dir.mkdir(exist_ok=True)
    original = studio.gallery_dir / "original.png"
    original.write_bytes(b"unrelated")
    await tracker.complete(
        job_id,
        image_files=[original.name],
        text_content=None,
        stats={"successful_candidate_id": "a"},
        source_urls=[base.removesuffix("/a") + "/legacy.png"],
    )
    assert (await studio.rearchive_history(job_id))["added"] == 1
    assert (await studio.rearchive_history(job_id))["replaced"] == 1
    assert len(tracker.get(job_id)["images"]) == 2
    assert original.read_bytes() == b"unrelated"
    assert [timeout for _, timeout in timeouts] == pytest.approx([2, 2], abs=0.1)


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [True, False])
async def test_rearchive_rejects_batch_parent(downloads, explicit):
    _, tracker, studio, _, timeouts = downloads
    parent = await tracker.begin(
        source="webui", prompt="batch", params={}, requester={}, batch_parent=explicit
    )
    job_id = parent["job_id"]
    if not explicit:
        await tracker.begin(
            source="webui",
            prompt="child",
            params={},
            requester={},
            parent_job_id=job_id,
        )
    await tracker.complete(
        job_id,
        image_files=[],
        text_content=None,
        stats={},
        source_urls=["https://example.test/parent.png"],
    )
    with pytest.raises(StudioServiceError, match="批量父任务") as exc:
        await studio.rearchive_history(job_id)
    assert exc.value.status_code == 409
    assert not timeouts
    assert not tracker.get(job_id)["images"]


@pytest.mark.asyncio
@pytest.mark.parametrize("during_download", [False, True])
async def test_rearchive_keeps_promoted_reference_handle(
    downloads, tmp_path, monkeypatch, during_download
):
    _, tracker, studio, _, timeouts = downloads
    library = ReferenceLibrary(tmp_path, validate_fn=studio._validate_image_bytes)
    studio.reference_library = library
    base = studio.config.provider_candidates[0].settings["api_base"].removesuffix("/a")
    job = await tracker.begin(
        source="plugin", prompt="promote", params={}, requester={}
    )
    job_id = job["job_id"]
    await record_generation_success(
        tracker,
        job_id,
        image_urls=[f"{base}/promoted.png"],
        image_paths=[],
        text_content=None,
        stats={},
        archive_images_fn=studio.archive_images,
    )
    name = tracker.get(job_id)["images"][0]
    timeouts.clear()
    started, resume = asyncio.Event(), asyncio.Event()
    download = studio._download_remote_image

    async def delayed(*args, **kwargs):
        data = await download(*args, **kwargs)
        started.set()
        await resume.wait()
        return data

    pending = None
    if during_download:
        monkeypatch.setattr(studio, "_download_remote_image", delayed)
        pending = asyncio.create_task(studio.rearchive_history(job_id))
        await asyncio.wait_for(started.wait(), timeout=3)
    entry = await studio.save_reference_from_payload(
        {"gallery_name": name, "label": "原图"}
    )
    resume.set()
    if pending is None:
        result = await studio.rearchive_history(job_id)
    else:
        result = await pending
    assert result["replaced"] == result["added"] == 0
    assert "参考图库" in result["failed"][0]["error"]
    assert len(timeouts) == int(during_download)
    assert tracker.get(job_id)["images"] == [entry["file"]]
    assert tracker.get(job_id)["source_images"][0]["image"] == entry["file"]
    assert library.file_path(entry["file"]).is_file()
    assert not (studio.gallery_dir / name).exists()
    library.file_path(entry["file"]).unlink()
    timeouts.clear()
    missing = await studio.rearchive_history(job_id)
    assert "参考图库" in missing["failed"][0]["error"]
    assert not timeouts
    assert tracker.get(job_id)["images"] == [entry["file"]]
    await library.close()


@pytest.mark.asyncio
async def test_rearchive_quota_failure_preserves_mapped_file_and_record(downloads):
    _, tracker, studio, _, _ = downloads
    base = studio.config.provider_candidates[0].settings["api_base"].removesuffix("/a")
    job = await tracker.begin(source="command", prompt="quota", params={}, requester={})
    job_id = job["job_id"]
    await record_generation_success(
        tracker,
        job_id,
        image_urls=[f"{base}/old.png"],
        image_paths=[],
        text_content=None,
        stats={},
        archive_images_fn=studio.archive_images,
    )
    before = tracker.get(job_id)
    path = studio.gallery_dir / before["images"][0]
    path.write_bytes(b"old")
    studio.config.webui_gallery_max_size_mb = 3 / 1024**2
    result = await studio.rearchive_history(job_id)
    assert result["replaced"] == result["added"] == 0
    assert "空间不足" in result["failed"][0]["error"]
    assert tracker.get(job_id) == before
    assert path.read_bytes() == b"old"
    assert list(studio.gallery_dir.iterdir()) == [path]


def test_resolve_download_timeouts_caps_attempt_to_total() -> None:
    assert resolve_download_timeouts(
        {"download_attempt_timeout": 60, "download_total_timeout": 10}
    ) == (10.0, 10.0)


def _download_session(status, iter_chunked):
    async def text():
        pytest.fail("下载图片时不应一次读取整个响应体")

    response = SimpleNamespace(
        status=status,
        reason="",
        headers={},
        content=SimpleNamespace(iter_chunked=iter_chunked),
        text=text,
    )
    return SimpleNamespace(get=Mock(return_value=nullcontext(response)))


@pytest.mark.asyncio
async def test_legacy_image_download_uses_candidate_attempt_timeout() -> None:
    async def chunks(size):
        yield b"busy"

    session = _download_session(503, chunks)
    client = GeminiAPIClient([])
    request_config = SimpleNamespace(
        provider_settings={
            "download_attempt_timeout": 7,
            "download_total_timeout": 20,
        }
    )

    result = await client._download_image(
        "https://example.test/image.png",
        session,
        request_config=request_config,
    )

    assert result == (None, None)
    assert session.get.call_args.kwargs["timeout"].total == 7.0


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", [b"", b"busy"])
async def test_download_image_limits_error_body_preview(prefix):
    consumed = 0

    async def chunks(size):
        nonlocal consumed
        if prefix:
            consumed += len(prefix)
            yield prefix
        for _ in range(100):
            consumed += size
            yield b"x" * size

    session = _download_session(503, chunks)
    result = await GeminiAPIClient([])._download_image("http://img/a.png", session)

    assert result == (None, None)
    assert 0 < consumed <= 4096
    if not prefix:
        assert consumed == 4096


@pytest.mark.asyncio
@pytest.mark.parametrize("overflow", [False, True])
async def test_download_image_streams_to_disk_before_eof(
    image_save_dir, monkeypatch, overflow
):
    limit = 256 * 1024
    monkeypatch.setattr("tl.tl_api._MAX_DOWNLOAD_IMAGE_BYTES", limit)
    partial_sizes = []

    async def chunks(size):
        for start in range(0, limit, size):
            yield b"x" * min(size, limit - start)
        partial_sizes.extend(p.stat().st_size for p in image_save_dir.glob("*.png"))
        if overflow:
            yield b"!"

    session = _download_session(200, chunks)
    result = await GeminiAPIClient([])._download_image("http://img/a.png", session)

    assert len(partial_sizes) == 1 and partial_sizes[0] > 0
    if overflow:
        assert result == (None, None)
        assert not list(image_save_dir.iterdir())
    else:
        url, path = result
        assert url == path
        assert Path(path).read_bytes() == b"x" * limit


@pytest.mark.asyncio
async def test_download_image_max_bytes_only_applies_to_http(
    image_save_dir, monkeypatch
):
    monkeypatch.setattr("tl.tl_api._MAX_DOWNLOAD_IMAGE_BYTES", 64)

    async def chunks(_size):
        yield b"x" * 100

    https = await GeminiAPIClient([])._download_image(
        "https://img/a.png",
        _download_session(200, chunks),
        proxy="http://proxy.test:8080",
    )
    assert https[1] is not None
    assert Path(https[1]).read_bytes() == b"x" * 100

    http = await GeminiAPIClient([])._download_image(
        "http://img/b.png",
        _download_session(200, chunks),
        proxy="http://proxy.test:8080",
    )
    assert http == (None, None)
    assert list(image_save_dir.glob("*.png")) == [Path(https[1])]


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError])
async def test_save_image_stream_removes_partial_file_on_error_or_cancellation(
    tmp_path, error_type
):
    path = tmp_path / "x.png"
    failure = error_type("read interrupted")

    async def stream():
        yield b"partial"
        if not path.is_file():
            pytest.fail("读取下一块时应已创建目标文件")
        raise failure

    save = _REAL_TL_UTILS.save_image_stream(stream(), target_path=path)
    if error_type is asyncio.CancelledError:
        with pytest.raises(asyncio.CancelledError) as exc:
            await save
        assert exc.value is failure
    else:
        assert await save is None
    assert not path.exists()


@pytest.mark.asyncio
async def test_save_image_data_removes_partial_file_on_write_failure(
    tmp_path, monkeypatch
):
    path = tmp_path / "partial.png"
    written = 0

    def write(data):
        nonlocal written
        written = path.write_bytes(data[:1])
        raise OSError("disk full")

    writer = Mock(return_value=nullcontext(SimpleNamespace(write=write)))
    monkeypatch.setattr(_REAL_TL_UTILS, "_build_image_path", lambda _: path)
    monkeypatch.setattr(_REAL_TL_UTILS, "open", writer, raising=False)

    assert await _REAL_TL_UTILS.save_image_data(b"partial") is None
    assert written == 1
    assert not path.exists()


@pytest.mark.asyncio
async def test_download_image_rejects_empty_http_200(image_save_dir):
    async def empty(_request):
        return web.Response(status=200, body=b"", content_type="image/png")

    app = web.Application()
    app.router.add_get("/empty.png", empty)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        url = str(server.make_url("/empty.png"))
        result = await GeminiAPIClient([])._download_image(url, session, proxy=None)
        assert result == (None, None)
        async with session.get(url) as response:
            assert await _REAL_TL_UTILS.save_image_stream(response.content) is None

    assert not list(image_save_dir.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 503])
async def test_download_image_deadline_interrupts_response_stream(
    image_save_dir, status
):
    interrupted = asyncio.Event()

    async def chunks(size):
        yield b"partial"
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            interrupted.set()
            raise

    # 模拟底层客户端未按时中断读取，验证请求时限仍能截断图片和错误摘要。
    session = _download_session(status, chunks)
    config = SimpleNamespace(request_deadline=asyncio.get_running_loop().time() + 0.05)
    async with asyncio.timeout(2):
        result = await GeminiAPIClient([])._download_image(
            "http://img/a.png", session, request_config=config
        )

    assert interrupted.is_set()
    assert result == (None, None)
    assert not list(image_save_dir.glob("*"))


@pytest.mark.asyncio
async def test_download_image_removes_file_when_deadline_expires_after_stream(
    image_save_dir, monkeypatch
):
    loop = asyncio.get_running_loop()
    original_time = loop.time
    clock = {"base": None, "late": False}
    path = image_save_dir / "late.png"

    def fake_time():
        if clock["base"] is None:
            clock["base"] = original_time()
        if clock["late"]:
            return clock["base"] + 2
        return original_time()

    async def chunks(_size):
        yield b"source"

    async def save_image(*args, **kwargs):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"late")
        clock["late"] = True
        return str(path)

    monkeypatch.setattr(loop, "time", fake_time)
    monkeypatch.setattr("tl.tl_api.save_image_stream", save_image)
    config = SimpleNamespace(
        provider_settings={
            "download_attempt_timeout": 1,
            "download_total_timeout": 1,
        }
    )

    result = await GeminiAPIClient([])._download_image(
        "http://img/late.png",
        _download_session(200, chunks),
        request_config=config,
    )

    assert result == (None, None)
    assert not path.exists()


@pytest.mark.asyncio
async def test_download_image_propagates_external_cancellation(image_save_dir):
    async def chunks(size):
        yield b"partial"
        raise asyncio.CancelledError

    session = _download_session(200, chunks)
    with pytest.raises(asyncio.CancelledError):
        await GeminiAPIClient([])._download_image("http://img/a.png", session)
    assert not list(image_save_dir.iterdir())


@pytest.mark.asyncio
async def test_download_image_is_cut_off_by_remaining_request_deadline():
    hits = 0

    async def slow_download(_request):
        nonlocal hits
        hits += 1
        await asyncio.sleep(0.3)
        return web.Response(body=_BLUE_PNG_BYTES, content_type="image/png")

    app = web.Application()
    app.router.add_get("/slow.png", slow_download)

    async with TestServer(app) as server:
        client = GeminiAPIClient([])
        request_config = SimpleNamespace(
            provider_settings={
                "download_attempt_timeout": 5,
                "download_total_timeout": 5,
            },
            request_deadline=asyncio.get_running_loop().time() + 0.05,
        )
        started = asyncio.get_running_loop().time()
        async with aiohttp.ClientSession() as session:
            result = await client._download_image(
                str(server.make_url("/slow.png")),
                session,
                request_config=request_config,
            )
        elapsed = asyncio.get_running_loop().time() - started

    assert result == (None, None)
    assert hits <= 1
    assert elapsed < 0.2


@pytest.mark.asyncio
async def test_download_image_with_expired_request_deadline_skips_http_request():
    hits = 0

    async def download(_request):
        nonlocal hits
        hits += 1
        return web.Response(body=_BLUE_PNG_BYTES, content_type="image/png")

    app = web.Application()
    app.router.add_get("/expired.png", download)

    async with TestServer(app) as server:
        client = GeminiAPIClient([])
        request_config = SimpleNamespace(
            provider_settings={
                "download_attempt_timeout": 5,
                "download_total_timeout": 5,
            },
            request_deadline=asyncio.get_running_loop().time() - 1,
        )
        async with aiohttp.ClientSession() as session:
            result = await client._download_image(
                str(server.make_url("/expired.png")),
                session,
                request_config=request_config,
            )

    assert result == (None, None)
    assert hits == 0


@pytest.mark.asyncio
async def test_download_image_enforces_declared_and_streamed_size_limits(
    image_save_dir, monkeypatch
):
    monkeypatch.setattr("tl.tl_api._MAX_DOWNLOAD_IMAGE_BYTES", 1024)

    async def declared_oversize(request):
        response = web.StreamResponse(
            headers={
                "Content-Type": "image/png",
                "Content-Length": "2048",
            }
        )
        await response.prepare(request)
        await response.write(b"x")
        await response.write_eof()
        return response

    async def streamed_oversize(request):
        response = web.StreamResponse(headers={"Content-Type": "image/png"})
        await response.prepare(request)
        await response.write(b"x" * 2048)
        await response.write_eof()
        return response

    async def small_image(_request):
        return web.Response(body=_BLUE_PNG_BYTES, content_type="image/png")

    app = web.Application()
    app.router.add_get("/declared.png", declared_oversize)
    app.router.add_get("/streamed.png", streamed_oversize)
    app.router.add_get("/small.png", small_image)

    request_config = SimpleNamespace(
        provider_settings={
            "download_attempt_timeout": 5,
            "download_total_timeout": 5,
        }
    )
    client = GeminiAPIClient([])
    async with TestServer(app) as server:
        async with aiohttp.ClientSession() as session:
            declared = await client._download_image(
                str(server.make_url("/declared.png")),
                session,
                request_config=request_config,
            )
            streamed = await client._download_image(
                str(server.make_url("/streamed.png")),
                session,
                request_config=request_config,
            )
            assert not list(image_save_dir.glob("*.png"))
            small = await client._download_image(
                str(server.make_url("/small.png")),
                session,
                request_config=request_config,
            )

    assert declared == (None, None)
    assert streamed == (None, None)
    assert small[0] == small[1]
    assert small[1] is not None
    assert Path(small[1]).is_file()
    assert Path(small[1]).read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.asyncio
async def test_download_timeout_exit_removes_saved_file(monkeypatch, tmp_path):
    saved = tmp_path / "late.png"

    class FakeTimeoutCtx:
        def __init__(self, _deadline):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            if exc_type is None:
                raise TimeoutError("deadline exceeded during context exit")
            return False

    response = SimpleNamespace(
        status=200,
        headers={"Content-Type": "image/png"},
        content=None,
        __aenter__=None,
    )

    class AsyncRespCtx:
        async def __aenter__(self):
            return response

        async def __aexit__(self, *args):
            return False

    session = SimpleNamespace(get=lambda *a, **k: AsyncRespCtx())

    async def fake_save_stream(_reader, _fmt, max_bytes=None, protect_paths=None):
        saved.write_bytes(b"\x89PNG\r\n\x1a\n")
        return str(saved)

    monkeypatch.setattr("tl.tl_api.save_image_stream", fake_save_stream)
    monkeypatch.setattr("asyncio.timeout_at", lambda d: FakeTimeoutCtx(d))

    client = GeminiAPIClient([])
    result = await client._download_image(
        "http://img.test/late.png",
        session,
    )
    assert result == (None, None)
    assert not saved.exists()
