"""通过本地 HTTP 服务验证生成图下载和画廊归档。"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import os
from contextlib import asynccontextmanager, nullcontext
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

from tl.api.openai_images import OpenAIImagesProvider
from tl.api_types import APIError, ApiRequestConfig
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
    monkeypatch.setattr("tl.tl_api.get_plugin_data_dir", lambda: tmp_path)
    monkeypatch.setattr("tl.tl_api.save_image_stream", _REAL_TL_UTILS.save_image_stream)
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(key, raising=False)
    return tmp_path / "images" / "downloads"


@pytest_asyncio.fixture
async def downloads(tmp_path, monkeypatch, image_save_dir):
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
        "b.png",
        "public-b.png",
    ]
    assert [timeout for _, timeout in timeouts] == pytest.approx([2, 2, 3, 3], abs=0.1)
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


def _download_session(status, iter_chunked, *, headers=None):
    async def text():
        pytest.fail("下载图片时不应一次读取整个响应体")

    response = SimpleNamespace(
        status=status,
        reason="",
        headers=headers or {},
        content=SimpleNamespace(iter_chunked=iter_chunked),
        text=text,
    )
    return SimpleNamespace(get=Mock(return_value=nullcontext(response)))


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [None, 42, "", " \t\r\n"])
async def test_download_image_skips_non_string_or_blank_url(image_save_dir, url):
    session = Mock()
    assert await GeminiAPIClient([])._download_image(url, session) == (None, None)
    session.get.assert_not_called()
    assert not image_save_dir.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content_type", "suffix"),
    [
        ("image/png", ".png"),
        (" IMAGE/JPEG ; charset=binary", ".jpg"),
        ("image/jpg", ".jpg"),
        ("image/webp", ".webp"),
        ("image/gif", ".gif"),
        ("image/bmp", ".bmp"),
    ],
)
async def test_download_image_uses_mime_extension(image_save_dir, content_type, suffix):
    async def chunks(size):
        yield _BLUE_PNG_BYTES

    session = _download_session(200, chunks, headers={"Content-Type": content_type})
    _, saved = await GeminiAPIClient([])._download_image("http://img/a", session)

    assert Path(saved).parent == image_save_dir
    assert Path(saved).suffix == suffix
    assert Path(saved).read_bytes() == _BLUE_PNG_BYTES


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_type",
    [r"image/..%2f..\evil", r"image/..\..\evil", "image/x/y", "image/abcdef"],
)
async def test_download_image_rejects_unsafe_mime_subtype(image_save_dir, content_type):
    image_save_dir.mkdir(parents=True)

    async def chunks(size):
        yield _BLUE_PNG_BYTES

    session = _download_session(200, chunks, headers={"Content-Type": content_type})
    result = await GeminiAPIClient([])._download_image("http://img/a", session)

    assert result == (None, None)
    assert not list(image_save_dir.iterdir())


@pytest.mark.asyncio
async def test_mixed_downloads_survive_image_cache_eviction(
    tmp_path, image_save_dir, monkeypatch
):
    monkeypatch.setattr(_REAL_TL_UTILS, "_image_cache_max_size_mb", 0.00001)
    monkeypatch.setitem(
        OpenAIImagesProvider.parse_response.__globals__,
        "save_base64_image",
        _REAL_TL_UTILS.save_base64_image,
    )
    old = tmp_path / "images" / "old.png"
    old.parent.mkdir()
    old.write_bytes(_BLUE_PNG_BYTES)

    async def chunks(size):
        yield _BLUE_PNG_BYTES

    urls, paths, _, _ = await OpenAIImagesProvider().parse_response(
        client=GeminiAPIClient([]),
        response_data={
            "data": [
                {"url": "http://img/a.png"},
                {"url": "https://img/b.png"},
                {"b64_json": base64.b64encode(_BLUE_PNG_BYTES).decode()},
                {"url": "http://img/c.png"},
            ]
        },
        session=_download_session(200, chunks),
        request_config=ApiRequestConfig(
            model="gpt-image-2", prompt="draw", proxy="http://proxy.test"
        ),
    )

    assert not old.exists()
    assert urls == paths and len(set(paths)) == 4
    assert {Path(paths[i]) for i in (0, 1, 3)} == set(image_save_dir.iterdir())
    assert Path(paths[2]).parent == old.parent
    assert all(Path(path).read_bytes() == _BLUE_PNG_BYTES for path in paths)


@pytest.mark.asyncio
async def test_download_removes_only_files_older_than_six_hours(
    image_save_dir, monkeypatch
):
    now = 1_800_000_000
    monkeypatch.setattr("tl.tl_api.time", SimpleNamespace(time=lambda: now))
    image_save_dir.mkdir(parents=True, exist_ok=True)
    stale = image_save_dir / "stale.png"
    boundary = image_save_dir / "boundary.png"
    for path, age in ((stale, 6 * 3600 + 1), (boundary, 6 * 3600)):
        path.write_bytes(b"previous")
        os.utime(path, (now - age, now - age))

    async def chunks(size):
        yield _BLUE_PNG_BYTES

    _, saved = await GeminiAPIClient([])._download_image(
        "http://img/new.png", _download_session(200, chunks)
    )
    assert not stale.exists()
    assert boundary.read_bytes() == b"previous"
    assert Path(saved).read_bytes() == _BLUE_PNG_BYTES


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
@pytest.mark.parametrize("scheme", ["http", "H\tt\rT\np"])
async def test_download_image_max_bytes_only_applies_to_http(
    image_save_dir, monkeypatch, scheme
):
    monkeypatch.setattr("tl.tl_api._MAX_DOWNLOAD_IMAGE_BYTES", 64)

    async def chunks(_size):
        yield b"x" * 100

    https = await GeminiAPIClient([])._download_image(
        "https://img/a.png",
        _download_session(200, chunks, headers={"Content-Length": "100"}),
        proxy="http://proxy.test:8080",
    )
    assert https[1] is not None
    assert Path(https[1]).read_bytes() == b"x" * 100

    http = await GeminiAPIClient([])._download_image(
        f"{scheme}://img/b.png",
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
async def test_download_image_rejects_empty_http_200(tmp_path, image_save_dir):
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
    assert not [p for p in (tmp_path / "images").iterdir() if p.is_file()]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "budget"),
    [(200, "request"), (503, "request"), (200, "attempt"), (200, "total")],
)
async def test_download_image_deadline_interrupts_response_stream(
    image_save_dir, status, budget
):
    interrupted = asyncio.Event()

    async def chunks(size):
        yield b"partial"
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            interrupted.set()
            raise

    # 底层会话不处理超时，只有下载器的绝对截止时间能打断读取。
    session = _download_session(status, chunks)
    config = SimpleNamespace(provider_settings={})
    if budget == "request":
        config.request_deadline = asyncio.get_running_loop().time() + 0.05
    else:
        config.provider_settings[f"download_{budget}_timeout"] = 0.05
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
    now = loop.time()
    monkeypatch.setattr(loop, "time", lambda: now)

    async def chunks(_size):
        nonlocal now
        yield b"source"
        now += 1

    config = SimpleNamespace(
        provider_settings={"download_attempt_timeout": 1, "download_total_timeout": 5}
    )

    result = await GeminiAPIClient([])._download_image(
        "http://img/late.png",
        _download_session(200, chunks),
        request_config=config,
    )

    assert result == (None, None)
    assert not list(image_save_dir.iterdir())


@pytest.mark.asyncio
async def test_download_image_propagates_external_cancellation(image_save_dir):
    async def chunks(size):
        yield b"partial"
        raise asyncio.CancelledError

    session = _download_session(200, chunks)
    with pytest.raises(asyncio.CancelledError):
        await GeminiAPIClient([])._download_image("http://img/a.png", session)
    session.get.assert_called_once()
    assert not list(image_save_dir.iterdir())


@pytest.mark.asyncio
async def test_download_image_is_cut_off_by_remaining_request_deadline(image_save_dir):
    release = asyncio.Event()

    async def slow_download(_request):
        await release.wait()
        return web.Response(body=_BLUE_PNG_BYTES, content_type="image/png")

    app = web.Application()
    app.router.add_get("/slow.png", slow_download)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        config = SimpleNamespace(
            request_deadline=asyncio.get_running_loop().time() + 0.05
        )
        try:
            async with asyncio.timeout(2):
                result = await GeminiAPIClient([])._download_image(
                    str(server.make_url("/slow.png")), session, request_config=config
                )
        finally:
            release.set()
    assert result == (None, None)
    assert not image_save_dir.exists()


@pytest.mark.asyncio
async def test_download_image_with_expired_request_deadline_skips_http_request():
    session = Mock()
    config = SimpleNamespace(request_deadline=asyncio.get_running_loop().time() - 1)
    result = await GeminiAPIClient([])._download_image(
        "http://img/expired.png", session, request_config=config
    )
    assert result == (None, None)
    session.get.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("scheme", ["http", "H\tt\rT\np"])
async def test_download_rejects_declared_size_over_50_mib_before_reading(
    image_save_dir, scheme
):
    chunks = Mock()
    session = _download_session(
        200, chunks, headers={"Content-Length": str(50 * 1024**2 + 1)}
    )
    result = await GeminiAPIClient([])._download_image(
        f"{scheme}://img/large.png", session
    )
    assert result == (None, None)
    chunks.assert_not_called()
    assert not image_save_dir.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_download_exit_removes_saved_file_on_timeout_or_cancellation(
    image_save_dir, cancel
):
    saved = []

    async def chunks():
        yield _BLUE_PNG_BYTES

    @asynccontextmanager
    async def get(url, **kwargs):
        yield SimpleNamespace(status=200, headers={}, content=chunks())
        saved.extend(image_save_dir.iterdir())
        if cancel:
            raise asyncio.CancelledError
        await asyncio.Event().wait()

    config = SimpleNamespace(provider_settings={"download_attempt_timeout": 0.05})
    download = GeminiAPIClient([])._download_image(
        "http://img/late.png", SimpleNamespace(get=get), request_config=config
    )
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await download
    else:
        async with asyncio.timeout(2):
            assert await download == (None, None)
    assert len(saved) == 1 and not saved[0].exists()


@pytest.mark.asyncio
async def test_download_in_session_workspace_subdir_survives_size_cleanup(
    monkeypatch, tmp_path
):
    from tl import tl_api
    from tl.session_image_dir import (
        SESSION_IMAGE_SUBDIR,
        _session_image_dir,
        cleanup_session_images_by_size,
    )

    ws_root = tmp_path / "workspace-1"
    session_dir = ws_root / SESSION_IMAGE_SUBDIR
    session_dir.mkdir(parents=True)
    monkeypatch.setattr(
        "tl.tl_api.get_plugin_data_dir", lambda: tmp_path / "plugin_data"
    )

    token = _session_image_dir.set(session_dir)
    try:
        dl_dir = tl_api._http_download_target_dir()
        assert dl_dir == session_dir / "downloads"
        assert dl_dir.is_relative_to(ws_root)

        # Big direct file in session_images triggers size eviction, while downloads subdir file survives.
        direct_file = session_dir / "old_image.png"
        direct_file.write_bytes(b"x" * 1024 * 1024)
        fresh_dl = dl_dir / "fresh_download.png"
        fresh_dl.write_bytes(b"y" * 1024 * 1024)
        cleanup_session_images_by_size(0.5)
        assert not direct_file.exists()
        assert fresh_dl.exists()
    finally:
        _session_image_dir.reset(token)


@pytest.mark.parametrize("symlink_at", ["parent", "target", "during_mkdir"])
def test_http_download_target_dir_rejects_symlinks(tmp_path, monkeypatch, symlink_at):
    from tl import tl_api

    session_dir = tmp_path / "session"
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setattr(tl_api, "current_session_image_dir", lambda: session_dir)

    def create_symlink(path, **kwargs):
        path.symlink_to(outside, target_is_directory=True)

    if symlink_at == "parent":
        create_symlink(session_dir)
    else:
        session_dir.mkdir()
        if symlink_at == "target":
            create_symlink(session_dir / "downloads")
        else:
            monkeypatch.setattr(Path, "mkdir", create_symlink)

    with pytest.raises(APIError, match="下载目录异常") as exc:
        tl_api._http_download_target_dir()
    assert exc.value.error_type == "api_error"
    assert exc.value.retryable is False
    assert not list(outside.iterdir())


def test_cleanup_stale_temp_downloads_skips_symlink(tmp_path):
    from tl import tl_api

    outside = tmp_path / "outside"
    outside.mkdir()
    stale = outside / "old.png"
    stale.write_bytes(b"keep")
    os.utime(stale, (1, 1))
    downloads = tmp_path / "downloads"
    downloads.symlink_to(outside, target_is_directory=True)

    tl_api._cleanup_stale_temp_downloads(downloads)

    assert stale.read_bytes() == b"keep"


def test_http_download_target_dir_falls_back_outside_images_direct_scan(
    monkeypatch, tmp_path
):
    from tl import tl_api

    monkeypatch.setattr(tl_api, "current_session_image_dir", lambda: None)
    monkeypatch.setattr("tl.tl_api.get_plugin_data_dir", lambda: tmp_path)
    dl_dir = tl_api._http_download_target_dir()
    assert dl_dir == tmp_path / "images" / "downloads"
    assert dl_dir.is_dir()
    assert dl_dir.parent == tmp_path / "images"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mime", "suffix"),
    [
        ("application/octet-stream", ".png"),
        ("image/svg+xml", ".svg"),
        ("image/x-png", ".png"),
        ("image/pjpeg", ".jpg"),
    ],
)
async def test_download_image_accepts_octet_stream_and_image_variants(
    image_save_dir, mime, suffix
):
    async def chunks(size):
        yield _BLUE_PNG_BYTES

    session = _download_session(200, chunks, headers={"Content-Type": mime})
    _, saved = await GeminiAPIClient([])._download_image(
        "http://example.test/img", session
    )
    assert saved is not None, f"{mime} should be accepted"
    assert Path(saved).suffix == suffix


@pytest.mark.asyncio
async def test_download_image_propagates_workspace_unavailable_error(monkeypatch):
    from tl.api_types import APIError as TlApiError

    def raise_ws_error():
        raise TlApiError("工作区未绑定", None, "workspace_unavailable")

    monkeypatch.setattr("tl.tl_api._http_download_target_dir", raise_ws_error)

    async def chunks(size):
        yield _BLUE_PNG_BYTES

    session = _download_session(200, chunks, headers={"Content-Type": "image/png"})
    client = GeminiAPIClient([])
    with pytest.raises(TlApiError) as exc:
        await client._download_image("http://example.test/ws.png", session)
    assert exc.value.error_type == "workspace_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mime", "suffix"),
    [("image/apng", ".png"), ("image/jxl", ".png"), ("image/heif", ".heic")],
)
async def test_download_image_accepts_apng_jxl_and_heif_extensions(
    image_save_dir, mime, suffix
):
    async def chunks(size):
        yield _BLUE_PNG_BYTES

    session = _download_session(200, chunks, headers={"Content-Type": mime})
    _, saved = await GeminiAPIClient([])._download_image(
        "http://example.test/fmt", session
    )
    assert saved is not None and Path(saved).suffix == suffix
