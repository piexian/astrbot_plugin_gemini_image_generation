"""通过本地 HTTP 服务验证生成图下载和画廊归档。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
from io import BytesIO
from pathlib import Path

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image

from tl.core.requests import GenerationRequest
from tl.core.stack import build_generation_stack
from tl.core.states import JobState
from tl.generation_tracker import GenerationTracker
from tl.plugin_config import PluginConfig, ProviderCandidate
from tl.tl_api import GeminiAPIClient
from tl.v2_tracking import TrackerProjection
from tl.web_studio_service import WebStudioService


@pytest_asyncio.fixture
async def downloads(tmp_path, monkeypatch):
    # conftest 替换了 tl_utils，这里用真实的流式保存函数写入测试目录。
    source = Path(__file__).resolve().parents[1] / "tl" / "tl_utils.py"
    spec = importlib.util.spec_from_file_location("tl._download_utils", source)
    utils = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(utils)
    monkeypatch.setattr(utils, "get_plugin_data_dir", lambda: tmp_path)
    monkeypatch.setattr("tl.tl_api.save_image_stream", utils.save_image_stream)
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(key, raising=False)

    image = BytesIO()
    Image.new("RGB", (8, 8), "blue").save(image, "PNG")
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

    async def download(request):
        if request.path == "/slow.png":
            await asyncio.sleep(0.4)
        if request.path == "/invalid.png":
            return web.Response(body=b"not-an-image", content_type="text/plain")
        return web.Response(body=image.getvalue(), content_type="image/png")

    app = web.Application()
    app.router.add_post("/{name}/v1/images/generations", generate)
    app.router.add_get("/{file}", download)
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
            for name, attempt, total in [("a", 2, 8), ("b", 8, 3), ("slow", 5, 0.1)]
        ]
        config = PluginConfig(
            provider_candidates=candidates[:2], provider_candidates_all=candidates
        )
        client = GeminiAPIClient(["local-fixture"])
        client.set_provider_candidates(config.provider_candidates, candidates)
        tracker = GenerationTracker(tmp_path, 20)
        studio = WebStudioService(client, tracker, config, tmp_path)
        service = build_generation_stack(
            client,
            [{"provider": "legacy", "model": "auto"}],
            tmp_path / "store",
            observers=[TrackerProjection(tracker, studio.archive_images)],
        )
        try:
            yield service, tracker, studio, calls, timeouts
        finally:
            await service.close()
            await tracker.close()
            await client.close()


@pytest.mark.asyncio
async def test_fill_uses_first_successful_candidate_for_each_url(downloads, tmp_path):
    service, tracker, studio, calls, timeouts = downloads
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
    assert all((tmp_path / "gallery" / name).is_file() for name in record["images"])
    assert "signature=" not in json.dumps(record)
    assert "signature=" not in json.dumps(job.result.to_storage_dict())
    assert len(timeouts) == 4
    assert dict(timeouts) == {
        "a.png": pytest.approx(2, abs=0.1),
        "public-a.png": pytest.approx(2, abs=0.1),
        "b.png": pytest.approx(3, abs=0.1),
        "public-b.png": pytest.approx(3, abs=0.1),
    }


@pytest.mark.asyncio
async def test_concurrent_signed_downloads_honor_studio_selection(downloads):
    service, tracker, studio, calls, timeouts = downloads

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
    assert dict(timeouts)["slow.png"] == pytest.approx(0.1, abs=0.01)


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
    )

    result = await studio.rearchive_history(record["job_id"])

    assert result["replaced"] == 0
    assert result["added"] == 0
    assert len(result["failed"]) == 1
    assert existing_path.read_bytes() == b"keep-me"
    assert tracker.get(record["job_id"])["images"] == [existing_name]
