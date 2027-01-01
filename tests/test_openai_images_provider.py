from __future__ import annotations

import asyncio
import importlib.util
import json
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image

from tl.api.openai_images import OpenAIImagesProvider, read_images_response
from tl.api_types import APIError, ApiRequestConfig
from tl.core.legacy_adapter import LegacyClientAdapter
from tl.core.requests import GenerationRequest, ProviderAttempt
from tl.plugin_config import ProviderCandidate
from tl.provider_capabilities import candidate_reference_limit, openai_images_capability
from tl.tl_api import GeminiAPIClient


def _load_real_tl_utils():
    source = Path(__file__).resolve().parents[1] / "tl" / "tl_utils.py"
    spec = importlib.util.spec_from_file_location(
        "tl._openai_images_test_utils", source
    )
    utils = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(utils)
    return utils


_REAL_TL_UTILS = _load_real_tl_utils()


class _ImageClient:
    def __init__(self, download_results):
        self.download_results = list(download_results)
        self.download_calls = []

    @staticmethod
    def _request_has_proxy(request_config):
        return bool(request_config and request_config.proxy)

    @staticmethod
    def _request_http_proxy(request_config):
        return request_config.proxy if request_config else None

    async def _download_image(self, image_url, session, **kwargs):
        self.download_calls.append((image_url, session, kwargs))
        result = self.download_results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


def _png_bytes() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (1, 1), "blue").save(buffer, "PNG")
    return buffer.getvalue()


class Response:
    status = 200
    headers = {"Content-Type": "text/event-stream"}

    def __init__(self, events, *, chunk_size=7):
        self.raw = "".join(
            f"event: {event['type']}\r\nid: 1\r\ndata: {json.dumps(event, ensure_ascii=False)}\r\n\r\n"
            for event in events
        ).encode()
        self.chunk_size = chunk_size
        self.content = self

    async def iter_any(self):
        for pos in range(0, len(self.raw), self.chunk_size):
            yield self.raw[pos : pos + self.chunk_size]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class RawResponse(Response):
    def __init__(self, frames, *, chunk_size=7):
        self.raw = "".join(
            f"data: {json.dumps(frame, ensure_ascii=False)}\r\n\r\n" for frame in frames
        ).encode()
        self.chunk_size = chunk_size
        self.content = self


def config(**overrides):
    return ApiRequestConfig(
        model=overrides.pop("model", "gpt-image-2.5-flare"),
        prompt="draw",
        api_type="openai_images",
        api_key="test",
        **overrides,
    )


PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
    "AAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


@pytest.mark.asyncio
async def test_native_stream_without_completion_is_not_retried():
    with pytest.raises(APIError) as error:
        await read_images_response(
            response=Response(
                [{"type": "image_edit.partial_image", "b64_json": "preview"}]
            )
        )
    assert error.value.error_type == "outcome_unknown"


@pytest.mark.asyncio
async def test_native_stream_skips_non_object_frames_before_completion(
    tmp_path, monkeypatch
):
    response_data = await read_images_response(
        response=RawResponse(
            [
                [],
                123,
                "heartbeat",
                {"type": ["not-a-string-type"]},
                {"type": "image_generation.completed", "b64_json": PNG_B64},
            ]
        )
    )

    assert response_data["data"][0]["b64_json"] == PNG_B64

    image_path = tmp_path / "generated.png"

    async def save_image(data, image_format, **kwargs):
        assert data == PNG_B64
        assert image_format == "png"
        assert kwargs["protect_paths"] == set()
        return str(image_path)

    monkeypatch.setitem(
        OpenAIImagesProvider.parse_response.__globals__, "save_base64_image", save_image
    )
    _, paths, _, _ = await OpenAIImagesProvider().parse_response(
        client=_ImageClient([]),
        response_data=response_data,
        session=object(),
        http_status=200,
        request_config=config(),
    )
    assert paths == [str(image_path)]


@pytest.mark.asyncio
async def test_native_stream_with_only_non_object_frames_is_outcome_unknown():
    with pytest.raises(APIError) as error:
        await read_images_response(response=RawResponse([[], "x"]))

    assert error.value.error_type == "outcome_unknown"
    assert error.value.retryable is False


def test_native_batch_and_reference_limits():
    candidate = SimpleNamespace(
        api_type="openai_images",
        model="gpt-image-2.5-flare",
        supports_image_edit=True,
        settings={"n": 10, "max_reference_images": 99},
    )
    assert openai_images_capability(candidate)["native_batch_limit"] == 10
    assert candidate_reference_limit(candidate) == 16
    candidate.settings["stream"] = True
    assert openai_images_capability(candidate)["native_batch_limit"] == 1

    # output_format 全系声明；input_fidelity 仅 1.5/mini 按模型声明，其余模型工作台隐藏
    flare = openai_images_capability(candidate)
    assert flare["parameters"]["output_format"]["enum"] == [
        "png",
        "jpeg",
        "webp",
        "gif",
        "svg",
    ]
    assert "input_fidelity" not in flare["parameters"]
    assert flare["unsupported_settings"] == {"input_fidelity"}
    one_five = SimpleNamespace(
        api_type="openai_images",
        model="gpt-image-1.5",
        supports_image_edit=True,
        settings={},
    )
    mini = SimpleNamespace(
        api_type="openai_images",
        model="gpt-image-1-mini",
        supports_image_edit=True,
        settings={},
    )
    one_five_enum = openai_images_capability(one_five)["parameters"]["input_fidelity"][
        "enum"
    ]
    mini_enum = openai_images_capability(mini)["parameters"]["input_fidelity"]["enum"]
    assert one_five_enum == ["low", "high"]
    assert mini_enum == ["low"]


@pytest.mark.asyncio
async def test_invalid_stream_batch_is_rejected():
    with pytest.raises(APIError):
        await OpenAIImagesProvider().build_request(
            client=object(), config=config(provider_settings={"n": 2, "stream": True})
        )
    # gif/svg 输出与流式、预览、批量互斥，请求构建期拒绝
    with pytest.raises(APIError) as error:
        await OpenAIImagesProvider().build_request(
            client=object(),
            config=config(provider_settings={"output_format": "gif", "stream": True}),
        )
    assert error.value.error_type == "invalid_parameter"
    with pytest.raises(APIError) as error:
        await OpenAIImagesProvider().build_request(
            client=object(),
            config=config(
                provider_settings={"output_format": "svg", "partial_images": 2}
            ),
        )
    assert error.value.error_type == "invalid_parameter"
    with pytest.raises(APIError) as error:
        await OpenAIImagesProvider().build_request(
            client=object(),
            config=config(provider_settings={"output_format": "svg", "n": 2}),
        )
    assert error.value.error_type == "invalid_parameter"
    # complexity 与 GIF 帧参数非法值拒绝
    with pytest.raises(APIError) as error:
        await OpenAIImagesProvider().build_request(
            client=object(), config=config(provider_settings={"complexity": "ultra"})
        )
    assert error.value.error_type == "invalid_parameter"
    with pytest.raises(APIError) as error:
        await OpenAIImagesProvider().build_request(
            client=object(),
            config=config(provider_settings={"output_format": "gif", "frame_count": 1}),
        )
    assert error.value.error_type == "invalid_parameter"
    with pytest.raises(APIError) as error:
        await OpenAIImagesProvider().build_request(
            client=object(),
            config=config(
                provider_settings={"output_format": "gif", "frame_duration_ms": 10}
            ),
        )
    assert error.value.error_type == "invalid_parameter"
    # generations 载荷携带新键，非 gif 时帧参数与 svg_model 静默忽略
    request = await OpenAIImagesProvider().build_request(
        client=object(),
        config=config(
            provider_settings={
                "complexity": "high",
                "output_format": "gif",
                "frame_count": 12,
                "frame_duration_ms": 300,
            }
        ),
    )
    assert request.payload["complexity"] == "high"
    assert request.payload["output_format"] == "gif"
    assert request.payload["frame_count"] == 12
    assert request.payload["frame_duration_ms"] == 300
    request = await OpenAIImagesProvider().build_request(
        client=object(),
        config=config(
            provider_settings={
                "output_format": "png",
                "frame_count": 12,
                "frame_duration_ms": 300,
                "svg_model": "o3",
            }
        ),
    )
    assert "frame_count" not in request.payload
    assert "frame_duration_ms" not in request.payload
    assert "svg" not in request.payload
    # svg 输出携带作者模型对象
    request = await OpenAIImagesProvider().build_request(
        client=object(),
        config=config(
            provider_settings={
                "output_format": "svg",
                "svg_model": "gpt-image-2.5-flare",
            }
        ),
    )
    assert request.payload["svg"] == {"model": "gpt-image-2.5-flare"}
    # edits：svg 对象以 JSON 字符串进表单
    form = await OpenAIImagesProvider()._prepare_edits_payload(
        client=object(),
        config=config(reference_images=[f"data:image/png;base64,{PNG_B64}"]),
        settings={"output_format": "svg", "svg_model": "o3"},
    )
    fields = {field[0]["name"]: field[2] for field in form["_form_data"]._fields}
    assert fields["svg"] == '{"model": "o3"}'
    # edits：input_fidelity 按模型门控
    with pytest.raises(APIError) as error:
        await OpenAIImagesProvider()._prepare_edits_payload(
            client=object(),
            config=config(reference_images=[f"data:image/png;base64,{PNG_B64}"]),
            settings={"input_fidelity": "low"},
        )
    assert error.value.error_type == "invalid_parameter"
    with pytest.raises(APIError) as error:
        await OpenAIImagesProvider()._prepare_edits_payload(
            client=object(),
            config=config(
                model="gpt-image-1-mini",
                reference_images=[f"data:image/png;base64,{PNG_B64}"],
            ),
            settings={"input_fidelity": "high"},
        )
    assert error.value.error_type == "invalid_parameter"
    form = await OpenAIImagesProvider()._prepare_edits_payload(
        client=object(),
        config=config(
            model="gpt-image-1.5",
            reference_images=[f"data:image/png;base64,{PNG_B64}"],
        ),
        settings={"input_fidelity": "high"},
    )
    fields = {field[0]["name"]: field[2] for field in form["_form_data"]._fields}
    assert fields["input_fidelity"] == "high"


@pytest.mark.asyncio
@pytest.mark.parametrize("proxy", [None, "http://proxy.test:8080"])
async def test_http_url_is_downloaded_with_or_without_proxy_and_legacy_deduplicates(
    tmp_path, proxy
):
    local_path = tmp_path / "downloaded.png"
    local_path.write_bytes(_png_bytes())
    client = _ImageClient([(str(local_path), str(local_path))])
    request_config = config()
    request_config = config(proxy=proxy)

    urls, paths, _, _ = await OpenAIImagesProvider().parse_response(
        client=client,
        response_data={"data": [{"url": "http://image.test/generated.png"}]},
        session=object(),
        http_status=200,
        request_config=request_config,
    )

    assert urls == [str(local_path)]
    assert paths == [str(local_path)]
    assert request_config.http_download_source_urls == {
        str(local_path): "http://image.test/generated.png"
    }
    assert client.download_calls[0][0] == "http://image.test/generated.png"
    assert client.download_calls[0][2] == {
        "use_cache": False,
        "request_config": request_config,
        "proxy": proxy,
        "protect_paths": set(),
    }

    adapter = LegacyClientAdapter(
        object(), provider="openai_images", model="gpt-image-2"
    )
    result = await adapter.parse_response(
        ((urls, paths, None, None), request_config),
        request=GenerationRequest(
            prompt="draw",
            source="test",
            metadata={"require_images": True},
        ),
        attempt=ProviderAttempt(number=1),
    )
    assert result.artifacts == (str(local_path),)
    assert result.archive_candidate_ids == {}


@pytest.mark.asyncio
async def test_http_downloads_are_protected_from_cache_eviction(tmp_path, monkeypatch):
    monkeypatch.setattr(_REAL_TL_UTILS, "get_plugin_data_dir", lambda: tmp_path)
    monkeypatch.setattr(_REAL_TL_UTILS, "current_session_image_dir", lambda: None)
    monkeypatch.setattr(_REAL_TL_UTILS, "_image_cache_max_size_mb", 0.0001)

    class DiskClient:
        def __init__(self):
            self.download_calls = []

        @staticmethod
        def _request_has_proxy(request_config):
            return False

        @staticmethod
        def _request_http_proxy(request_config):
            return None

        async def _download_image(self, image_url, session, **kwargs):
            self.download_calls.append((image_url, kwargs))
            content = image_url.rsplit("/", 1)[-1][0].upper().encode() * 200

            async def chunks():
                yield content

            path = await _REAL_TL_UTILS.save_image_stream(
                chunks(), protect_paths=kwargs["protect_paths"]
            )
            return path, path

    client = DiskClient()
    urls, paths, _, _ = await OpenAIImagesProvider().parse_response(
        client=client,
        response_data={
            "data": [
                {"url": "http://image.test/a.png"},
                {"url": "http://image.test/b.png"},
                {"url": "http://image.test/a.png"},
            ]
        },
        session=object(),
        http_status=200,
        request_config=config(),
    )

    assert len(client.download_calls) == 2
    assert all(Path(path).is_file() for path in paths)
    assert [Path(path).read_bytes() for path in paths] == [b"A" * 200, b"B" * 200]
    assert client.download_calls[1][1]["protect_paths"] == {paths[0]}
    assert urls == paths


@pytest.mark.asyncio
async def test_https_url_without_proxy_keeps_direct_url():
    client = _ImageClient([])
    image_url = "https://image.test/generated.png?a=1&amp;b=2"

    urls, paths, _, _ = await OpenAIImagesProvider().parse_response(
        client=client,
        response_data={"data": [{"url": image_url}]},
        session=object(),
        http_status=200,
        request_config=config(),
    )

    assert urls == [image_url]
    assert paths == []
    assert client.download_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("download_result", "expected"),
    [
        (
            ("/tmp/downloaded.png", "/tmp/downloaded.png"),
            (["/tmp/downloaded.png"], ["/tmp/downloaded.png"]),
        ),
        ((None, None), None),
    ],
)
async def test_https_url_with_proxy_keeps_existing_download_behavior(
    download_result, expected
):
    client = _ImageClient([download_result])
    request_config = config(proxy="http://proxy.test:8080")
    image_url = "https://image.test/generated.png"

    if expected is None:
        with pytest.raises(APIError) as error:
            await OpenAIImagesProvider().parse_response(
                client=client,
                response_data={"data": [{"url": image_url}]},
                session=object(),
                http_status=200,
                request_config=request_config,
            )
        assert error.value.error_type == "no_image"
    else:
        urls, paths, _, _ = await OpenAIImagesProvider().parse_response(
            client=client,
            response_data={"data": [{"url": image_url}]},
            session=object(),
            http_status=200,
            request_config=request_config,
        )
        assert (urls, paths) == expected

    assert client.download_calls[0][0] == image_url
    assert client.download_calls[0][2]["proxy"] == "http://proxy.test:8080"


@pytest.mark.asyncio
@pytest.mark.parametrize("download_result", [(None, None), ("", "")])
async def test_http_download_failure_is_outcome_unknown_without_url_fallback(
    download_result,
):
    client = _ImageClient([download_result])
    image_url = "http://image.test/missing.png"

    with pytest.raises(APIError) as error:
        await OpenAIImagesProvider().parse_response(
            client=client,
            response_data={"data": [{"url": image_url}]},
            session=object(),
            http_status=200,
            request_config=config(),
        )

    assert error.value.error_type == "outcome_unknown"
    assert error.value.retryable is False
    assert client.download_calls[0][0] == image_url


@pytest.mark.asyncio
async def test_http_download_propagates_cancellation():
    client = _ImageClient([asyncio.CancelledError()])

    with pytest.raises(asyncio.CancelledError):
        await OpenAIImagesProvider().parse_response(
            client=client,
            response_data={"data": [{"url": "http://image.test/cancel.png"}]},
            session=object(),
            http_status=200,
            request_config=config(),
        )


@pytest.mark.asyncio
async def test_http_download_failure_on_second_image_discards_partial_output(tmp_path):
    first_path = tmp_path / "first.png"
    first_path.write_bytes(_png_bytes())
    client = _ImageClient([(str(first_path), str(first_path)), (None, None)])

    with pytest.raises(APIError) as error:
        await OpenAIImagesProvider().parse_response(
            client=client,
            response_data={
                "data": [
                    {"url": "http://image.test/first.png"},
                    {"url": "http://image.test/second.png"},
                ]
            },
            session=object(),
            http_status=200,
            request_config=config(),
        )

    assert error.value.error_type == "outcome_unknown"
    assert error.value.retryable is False
    assert [call[0] for call in client.download_calls] == [
        "http://image.test/first.png",
        "http://image.test/second.png",
    ]
    assert not first_path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError])
async def test_http_download_cleanup_on_parse_error_or_cancellation(
    tmp_path, monkeypatch, error_type
):
    first = tmp_path / "first.png"
    first.write_bytes(_png_bytes())
    previous = tmp_path / "previous.png"
    previous.write_bytes(b"keep")
    client = _ImageClient([(str(first), str(first))])
    request_config = config()
    failure = error_type("save interrupted")

    async def fail_save(*args, **kwargs):
        raise failure

    monkeypatch.setitem(
        OpenAIImagesProvider.parse_response.__globals__, "save_base64_image", fail_save
    )
    with pytest.raises(error_type) as exc:
        await OpenAIImagesProvider().parse_response(
            client=client,
            response_data={
                "data": [{"url": "http://img/first.png"}, {"b64_json": PNG_B64}]
            },
            session=object(),
            request_config=request_config,
        )

    assert exc.value is failure
    assert not first.exists()
    assert previous.read_bytes() == b"keep"
    assert request_config.http_download_source_urls == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_url", ["http://img.test/pic?a=1&b=2", " http://img.test/pic?a=1&amp;b=2 "]
)
async def test_http_url_is_downloaded_only_once_when_response_repeats_it(
    tmp_path, first_url
):
    local_path = tmp_path / "downloaded.png"
    local_path.write_bytes(_png_bytes())
    image_url = "http://img.test/pic?a=1&b=2"
    client = _ImageClient([(str(local_path), str(local_path))])
    request_config = config()

    urls, paths, _, _ = await OpenAIImagesProvider().parse_response(
        client=client,
        response_data={"data": [{"url": first_url}, {"url": image_url}]},
        session=object(),
        http_status=200,
        request_config=request_config,
    )

    assert urls == [str(local_path)]
    assert paths == [str(local_path)]
    assert [call[0] for call in client.download_calls] == [first_url]
    assert request_config.http_download_source_urls == {str(local_path): image_url}


@pytest.mark.asyncio
async def test_http_download_normalizes_escaped_urls_only_once(tmp_path):
    double_escaped = "http://img.test/pic?a=1&amp;amp;b=2"
    escaped = "http://img.test/pic?a=1&amp;b=2"
    plain = "http://img.test/pic?a=1&b=2"
    first, second = (str(tmp_path / name) for name in ("first.png", "second.png"))
    client = _ImageClient([(first, first), (second, second)])
    request_config = config()

    urls, paths, _, _ = await OpenAIImagesProvider().parse_response(
        client=client,
        response_data={
            "data": [{"url": url} for url in (double_escaped, escaped, plain)]
        },
        session=object(),
        request_config=request_config,
    )

    assert urls == paths == [first, second]
    assert [call[0] for call in client.download_calls] == [double_escaped, escaped]
    assert request_config.http_download_source_urls == {first: escaped, second: plain}


@pytest.mark.asyncio
async def test_concurrent_http_downloads_keep_separate_source_maps(
    tmp_path, monkeypatch
):
    client = GeminiAPIClient([])
    both_downloading = asyncio.Barrier(2)
    seen_maps = {}

    async def download(url, session, **kwargs):
        await both_downloading.wait()
        path = tmp_path / url.rsplit("/", 1)[-1]
        path.write_bytes(_png_bytes())
        return str(path), str(path)

    async def generate_single(config, **kwargs):
        _, paths, _, _ = await OpenAIImagesProvider().parse_response(
            client=client,
            response_data={"data": [{"url": f"http://img/{config.prompt}.png"}]},
            session=object(),
            request_config=config,
        )
        seen_maps[config.prompt] = dict(config.http_download_source_urls)
        return [], paths, None, None

    async def run(name):
        request = config()
        request.prompt = name
        await client.generate_image(request)

    monkeypatch.setattr(client, "_download_image", download)
    monkeypatch.setattr(client, "_generate_image_single", generate_single)
    await asyncio.wait_for(asyncio.gather(run("a"), run("b")), timeout=3)
    for name in ("a", "b"):
        expected_path = str(tmp_path / f"{name}.png")
        assert seen_maps[name] == {expected_path: f"http://img/{name}.png"}


@pytest.mark.asyncio
async def test_http_url_downloads_real_bytes_and_generation_posts_once(
    tmp_path, monkeypatch
):
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(_REAL_TL_UTILS, "get_plugin_data_dir", lambda: tmp_path)
    monkeypatch.setattr("tl.tl_api.save_image_stream", _REAL_TL_UTILS.save_image_stream)
    # 内网 http:// 本机落盘是 openai_images 的预期能力。

    png = _png_bytes()
    counts = {"post": 0, "get": 0}
    requested_paths = []

    async def generate(_request):
        counts["post"] += 1
        url = f" {server.make_url('/generated.png')}?a=1&amp;amp;b=2 "
        return web.json_response({"data": [{"url": url}]})

    async def download(request):
        counts["get"] += 1
        requested_paths.append(request.raw_path)
        return web.Response(body=png, content_type="image/png")

    app = web.Application()
    app.router.add_post("/v1/images/generations", generate)
    app.router.add_get("/generated.png", download)

    async with TestServer(app) as server:
        client = GeminiAPIClient(["local-key"])
        try:
            urls, paths, _, _ = await client._generate_image_single(
                config=config(api_base=str(server.make_url("/"))),
                max_retries=3,
                total_timeout=10,
            )
        finally:
            await client.close()

    assert counts == {"post": 1, "get": 1}
    assert requested_paths == ["/generated.png?a=1&amp;b=2"]
    assert urls == paths
    assert len(paths) == 1
    saved = Path(paths[0])
    assert saved.is_file()
    assert saved.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert saved.stat().st_size > 0
    assert not paths[0].startswith("http://")


@pytest.mark.asyncio
async def test_native_stream_outcome_unknown_does_not_repeat_post(monkeypatch):
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(key, raising=False)
    counts = {"post": 0}

    async def generate(_request):
        counts["post"] += 1
        return web.Response(
            text="data: []\n\ndata: 123\n\n", content_type="text/event-stream"
        )

    app = web.Application()
    app.router.add_post("/local/v1/images/generations", generate)

    async with TestServer(app) as server:
        candidate = ProviderCandidate(
            id="local",
            api_type="openai_images",
            settings={
                "api_base": str(server.make_url("/local")),
                "api_keys": ["local-key"],
                "model": "gpt-image-1",
            },
        )
        client = GeminiAPIClient(["local-key"])
        client.set_provider_candidates([candidate])
        try:
            with pytest.raises(APIError) as error:
                await client.generate_image(config(), max_retries=3, total_timeout=10)
        finally:
            await client.close()

    assert error.value.error_type == "outcome_unknown"
    assert error.value.retryable is False
    assert counts["post"] == 1


@pytest.mark.asyncio
async def test_http_download_failure_stops_provider_polling_before_next_candidate(
    monkeypatch,
):
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(key, raising=False)
    counts = {"a_post": 0, "b_post": 0, "download": 0}

    async def generate(request):
        name = request.match_info["name"]
        counts[f"{name}_post"] += 1
        image_name = "missing.png" if name == "a" else "ok.png"
        return web.json_response(
            {"data": [{"url": str(server.make_url(f"/{image_name}"))}]}
        )

    async def download(request):
        counts["download"] += 1
        if request.path == "/missing.png":
            return web.Response(status=404)
        return web.Response(body=_png_bytes(), content_type="image/png")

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
                    "api_keys": ["local-key"],
                    "model": "gpt-image-1",
                },
            )
            for name in ("a", "b")
        ]
        client = GeminiAPIClient(["local-key"])
        client.set_provider_candidates(candidates)
        try:
            with pytest.raises(APIError) as error:
                await client.generate_image(config(), max_retries=3, total_timeout=10)
        finally:
            await client.close()

    assert error.value.error_type == "outcome_unknown"
    assert error.value.retryable is False
    assert counts == {"a_post": 1, "b_post": 0, "download": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate", [False, True])
async def test_http_download_keeps_revised_prompt(tmp_path, duplicate):
    local_path = tmp_path / "downloaded.png"
    local_path.write_bytes(_png_bytes())
    client = _ImageClient([(str(local_path), str(local_path))])
    image_url = "http://img.test/a.png"
    data = [{"url": image_url, "revised_prompt": "修订版"}]
    if duplicate:
        data.insert(0, {"url": image_url})

    urls, paths, text_content, _ = await OpenAIImagesProvider().parse_response(
        client=client,
        response_data={"data": data},
        session=object(),
        http_status=200,
        request_config=config(),
    )

    assert urls == [str(local_path)]
    assert paths == [str(local_path)]
    assert text_content == "修订提示词: 修订版"
    assert [call[0] for call in client.download_calls] == [image_url]


@pytest.mark.asyncio
async def test_malformed_url_scheme_handling_preserves_https_behavior():
    client = _ImageClient([])
    with pytest.raises(APIError) as error:
        await OpenAIImagesProvider().parse_response(
            client=client,
            response_data={"data": [{"url": "http://[::1"}]},
            session=object(),
            http_status=200,
            request_config=config(),
        )
    assert error.value.error_type == "outcome_unknown"
    assert error.value.retryable is False
    assert client.download_calls == []

    https_client = _ImageClient([])
    urls, paths, _, _ = await OpenAIImagesProvider().parse_response(
        client=https_client,
        response_data={"data": [{"url": "https://[::1"}]},
        session=object(),
        http_status=200,
        request_config=config(),
    )
    assert urls == ["https://[::1"]
    assert paths == []
    assert https_client.download_calls == []
