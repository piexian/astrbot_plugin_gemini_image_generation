"""load_reference_bytes：data URI/本地路径/URL 的共享参考图解析回归。

复现 job-143ae2afb961：Studio 把画廊/上传参考图解析为本地绝对路径后，
openai_images 的 edits 只认 base64，直接报「无法解码参考图为二进制数据」。
"""

from __future__ import annotations

import base64
import importlib.util
import sys
import types
from pathlib import Path
from urllib.parse import unquote, urlparse

import pytest

from tl.api.openai_images import OpenAIImagesProvider
from tl.api.reference_pipeline import load_reference_bytes
from tl.api_types import APIError, ApiRequestConfig

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
PNG_B64 = base64.b64encode(PNG_BYTES).decode()


class FakeClient:
    """模仿 GeminiAPIClient._normalize_reference_image_input 的输入约定。"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def _normalize_reference_image_input(
        self, image_input, image_input_mode="force_base64", request_proxy=None
    ):
        self.calls.append((str(image_input), image_input_mode, request_proxy))
        text = str(image_input)
        if text.startswith("file://"):
            path = Path(unquote(urlparse(text).path))
            return "image/png", base64.b64encode(path.read_bytes()).decode()
        if text.startswith(("http://", "https://")):
            return "image/png", PNG_B64
        return None, None


def _config(**overrides) -> ApiRequestConfig:
    kwargs: dict = {
        "model": "gpt-image-2",
        "prompt": "改成一位黑发碧眼的魔女",
        "api_type": "openai_images",
        "api_key": "fake-key",
    }
    kwargs.update(overrides)
    return ApiRequestConfig(**kwargs)


@pytest.fixture
def png_file(tmp_path) -> Path:
    path = tmp_path / "gallery-ref.png"
    path.write_bytes(PNG_BYTES)
    return path


@pytest.mark.asyncio
async def test_data_uri_and_bare_base64_fast_path_needs_no_client() -> None:
    config = _config()
    assert (
        await load_reference_bytes(
            object(), config, f"data:image/png;base64,{PNG_B64}", log_prefix="[t]"
        )
        == PNG_BYTES
    )
    assert (
        await load_reference_bytes(object(), config, PNG_B64, log_prefix="[t]")
        == PNG_BYTES
    )


@pytest.mark.asyncio
async def test_local_path_resolves_via_shared_normalizer(png_file) -> None:
    """Studio 场景：参考图是本地绝对路径，必须转 file:// 后走共享归一化。"""
    client = FakeClient()
    data = await load_reference_bytes(
        client, _config(), str(png_file), log_prefix="[openai_images]"
    )
    assert data == PNG_BYTES
    assert client.calls[0][0].startswith("file://")
    assert client.calls[0][1] == "force_base64"
    assert client.calls[0][2] is None


@pytest.mark.asyncio
async def test_remote_url_passes_candidate_proxy() -> None:
    client = FakeClient()
    data = await load_reference_bytes(
        client,
        _config(proxy="socks5://fake:1080"),
        "https://cdn.example/ref.png",
        log_prefix="[t]",
    )
    assert data == PNG_BYTES
    assert client.calls[0][0] == "https://cdn.example/ref.png"
    assert client.calls[0][2] == "socks5://fake:1080"


@pytest.mark.asyncio
async def test_undecodable_input_without_normalizer_returns_none() -> None:
    """旧语义保留：无法解析时返回 None，由调用方抛不可重试错误。"""
    assert (
        await load_reference_bytes(
            object(), _config(), "not-an-image", log_prefix="[t]"
        )
        is None
    )
    assert await load_reference_bytes(object(), _config(), "", log_prefix="[t]") is None


@pytest.mark.asyncio
async def test_openai_images_edits_accepts_local_paths(png_file) -> None:
    provider = OpenAIImagesProvider()
    payload = await provider._prepare_edits_payload(
        client=FakeClient(),
        config=_config(reference_images=[str(png_file)]),
        settings={},
    )
    assert payload["_multipart"] is True
    values = [field[2] for field in payload["_form_data"]._fields]
    assert PNG_BYTES in values


@pytest.mark.asyncio
async def test_openai_images_edits_multi_refs_and_garbage_skipped(png_file) -> None:
    provider = OpenAIImagesProvider()
    payload = await provider._prepare_edits_payload(
        client=FakeClient(),
        config=_config(
            reference_images=[f"data:image/png;base64,{PNG_B64}", str(png_file)]
        ),
        settings={},
    )
    images = [field for field in payload["_form_data"]._fields if field[2] == PNG_BYTES]
    assert len(images) == 2
    # 解析失败的附加参考图跳过而不中断
    payload = await provider._prepare_edits_payload(
        client=object(),
        config=_config(reference_images=[f"data:image/png;base64,{PNG_B64}", "broken"]),
        settings={},
    )
    images = [field for field in payload["_form_data"]._fields if field[2] == PNG_BYTES]
    assert len(images) == 1


@pytest.mark.asyncio
async def test_openai_images_edits_undecodable_first_ref_keeps_error(png_file) -> None:
    provider = OpenAIImagesProvider()
    with pytest.raises(APIError) as error:
        await provider._prepare_edits_payload(
            client=object(),
            config=_config(reference_images=["not-an-image"]),
            settings={},
        )
    assert "无法解码参考图" in str(error.value)
    assert error.value.retryable is False


@pytest.mark.asyncio
async def test_bare_base64_alphabet_path_prefers_file_over_decode(
    tmp_path, monkeypatch
) -> None:
    """无扩展名、恰好是合法 base64 的相对路径必须按文件读取，而不是误解码。"""
    (tmp_path / "abcd").write_bytes(PNG_BYTES)
    monkeypatch.chdir(tmp_path)
    client = FakeClient()
    data = await load_reference_bytes(client, _config(), "abcd", log_prefix="[t]")
    assert data == PNG_BYTES
    assert client.calls[0][0].endswith("/abcd")
    assert client.calls[0][0].startswith("file://")


def _load_reference_image(monkeypatch: pytest.MonkeyPatch):
    root = Path(__file__).resolve().parents[1]

    fake_pil = types.ModuleType("PIL")
    fake_pil.__path__ = []
    fake_image = types.ModuleType("PIL.Image")

    def fail_open(*args, **kwargs):
        raise AssertionError("supported reference image bytes should not be re-encoded")

    fake_image.open = fail_open
    fake_pil.Image = fake_image
    monkeypatch.setitem(sys.modules, "PIL", fake_pil)
    monkeypatch.setitem(sys.modules, "PIL.Image", fake_image)

    module_name = "real_reference_image"
    spec = importlib.util.spec_from_file_location(
        module_name,
        root / "tl" / "reference_image.py",
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, module)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_normalize_reference_image_input_base64_invalid(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    module = _load_reference_image(monkeypatch)

    mime_type, encoded = await module.normalize_reference_image_input(
        "not-a-valid-base64-string!!!",
        image_cache_dir=tmp_path,
    )

    assert mime_type is None
    assert encoded is None


@pytest.mark.asyncio
async def test_normalize_reference_image_input_decodes_file_url(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    module = _load_reference_image(monkeypatch)
    raw_png = b"\x89PNG\r\n\x1a\n" + b"image-bytes"
    image_path = tmp_path / "image with space.png"
    image_path.write_bytes(raw_png)

    mime_type, encoded = await module.normalize_reference_image_input(
        image_path.as_uri(),
        image_cache_dir=tmp_path,
    )

    assert mime_type == "image/png"
    assert base64.b64decode(encoded) == raw_png


@pytest.mark.asyncio
async def test_normalize_reference_image_input_decodes_bare_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    module = _load_reference_image(monkeypatch)
    raw_png = b"\x89PNG\r\n\x1a\n" + b"bare-path-bytes"
    image_path = tmp_path / "bare image.png"
    image_path.write_bytes(raw_png)

    mime_type, encoded = await module.normalize_reference_image_input(
        str(image_path),
        image_cache_dir=tmp_path,
    )

    assert mime_type == "image/png"
    assert base64.b64decode(encoded) == raw_png


@pytest.mark.asyncio
async def test_normalize_reference_image_input_missing_and_overlong_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    module = _load_reference_image(monkeypatch)

    assert await module.normalize_reference_image_input(
        str(tmp_path / "missing.png"),
        image_cache_dir=tmp_path,
    ) == (None, None)
    assert await module.normalize_reference_image_input(
        "/" + "x" * 5000,
        image_cache_dir=tmp_path,
    ) == (None, None)
