from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

import tl.api.sensenova as sensenova_module
from tl.api_types import APIError, ApiRequestConfig
from tl.provider_capabilities import (
    candidate_capability,
    candidate_reference_limit,
    sensenova_capability,
)
from tl.provider_hooks import sensenova_edit_capability


def _config(
    model: str | None,
    *,
    settings: dict[str, Any] | None = None,
    refs: list[str] | None = None,
    resolution: str | None = "1K",
    aspect_ratio: str | None = "1:1",
    suppress_resolution: bool = False,
    api_base: str | None = None,
) -> ApiRequestConfig:
    return ApiRequestConfig(
        model=model,
        prompt="a cat in a garden",
        api_type="sensenova",
        api_base=api_base,
        api_key="test-key",
        provider_settings=settings or {},
        resolution=resolution,
        aspect_ratio=aspect_ratio,
        reference_images=refs,
        suppress_resolution=suppress_resolution,
        image_input_mode="auto",
    )


async def _build(
    model: str | None,
    *,
    settings: dict[str, Any] | None = None,
    refs: list[str] | None = None,
    resolution: str | None = "1K",
    aspect_ratio: str | None = "1:1",
    suppress_resolution: bool = False,
    api_base: str | None = None,
):
    return await sensenova_module.SenseNovaProvider().build_request(
        client=object(),
        config=_config(
            model,
            settings=settings,
            refs=refs,
            resolution=resolution,
            aspect_ratio=aspect_ratio,
            suppress_resolution=suppress_resolution,
            api_base=api_base,
        ),
    )


def _call_strings(mock: Any) -> str:
    return " ".join(
        " ".join(str(part) for part in call.args)
        for call in mock.warning.call_args_list
    )


def _candidate(model: str, *, max_reference_images: int = 10) -> Any:
    return SimpleNamespace(
        id=f"sensenova#{model}",
        api_type="sensenova",
        model=model,
        settings={
            "model": model,
            "api_keys": ["test-key"],
            "max_reference_images": max_reference_images,
        },
        supports_image_edit=True,
        model_alias=None,
    )


@pytest.mark.asyncio
async def test_u16_lite_generation_and_edit_requests() -> None:
    generation = await _build("sensenova-u1.6-lite")
    assert generation.url == "https://token.sensenova.cn/v1/images/generations"
    assert generation.headers["Authorization"] == "Bearer test-key"
    assert generation.payload["model"] == "sensenova-u1.6-lite"
    assert generation.payload["prompt"] == "a cat in a garden"
    assert generation.payload["size"] == "1024x1024"
    assert generation.payload["watermark"] is False
    assert generation.payload["response_format"] == "b64_json"
    assert generation.payload["prompt_extend"] is False
    assert generation.payload["output_format"] == "png"
    assert "n" not in generation.payload

    edited = await _build(
        "sensenova-u1.6-lite",
        refs=["https://example.com/a.png", "https://example.com/b.png"],
    )
    assert edited.url == "https://token.sensenova.cn/v1/images/edits"
    assert edited.payload["images"] == [
        {"image_url": "https://example.com/a.png"},
        {"image_url": "https://example.com/b.png"},
    ]
    assert edited.payload["prompt"] == "a cat in a garden"
    assert edited.payload["size"] == "1024x1024"


@pytest.mark.asyncio
async def test_edit_can_suppress_resolution_and_u1_pro_uses_both_routes() -> None:
    edited = await _build(
        "sensenova-u1.6-lite",
        refs=["https://example.com/a.png"],
        suppress_resolution=True,
    )
    assert edited.url.endswith("/v1/images/edits")
    assert "size" not in edited.payload

    with patch.object(sensenova_module, "logger"):
        generated = await _build("SenseNova-U1-Pro")
        pro_edit = await _build(
            "SenseNova-U1-Pro",
            refs=["https://example.com/a.png"],
        )
    assert generated.url.endswith("/v1/images/generations")
    assert pro_edit.url.endswith("/v1/images/edits")
    assert generated.payload["model"] == "SenseNova-U1-Pro"
    assert pro_edit.payload["images"] == [{"image_url": "https://example.com/a.png"}]


@pytest.mark.parametrize(
    "model",
    [
        "sensenova-u1.5-lite",
        "sensenova-u1.5-fast",
        "sensenova-u1-fast",
        "gpt-image-1",
    ],
)
@pytest.mark.parametrize(
    "refs", [None, ["https://example.com/a.png"]], ids=["generation", "edit"]
)
@pytest.mark.asyncio
async def test_removed_or_invalid_models_raise_without_retry(
    model: str, refs: list[str] | None
) -> None:
    with pytest.raises(APIError) as caught:
        await _build(model, refs=refs)

    error = caught.value
    assert error.error_type == "unsupported_model"
    assert error.retryable is False
    assert "不支持" in error.message or "下架" in error.message


@pytest.mark.parametrize("model", [None, ""])
@pytest.mark.asyncio
async def test_empty_model_falls_back_to_u16_lite(model: str | None) -> None:
    request = await _build(model)
    assert request.url.endswith("/v1/images/generations")
    assert request.payload["model"] == "sensenova-u1.6-lite"


@pytest.mark.parametrize(
    ("model", "prompt_extend", "expects_warning"),
    [
        ("sensenova-u1-pro", False, True),
        ("sensenova-u1-pro", True, False),
        ("sensenova-u1.6-lite", False, False),
        ("sensenova-u1.6-lite", True, False),
    ],
)
@pytest.mark.asyncio
async def test_prompt_extend_is_forced_only_for_u1_pro(
    model: str, prompt_extend: bool, expects_warning: bool
) -> None:
    with patch.object(sensenova_module, "logger") as mock_logger:
        request = await _build(
            model,
            settings={"prompt_extend": prompt_extend},
        )

    assert request.payload["prompt_extend"] is (prompt_extend or model.endswith("pro"))
    warning_text = _call_strings(mock_logger)
    if expects_warning:
        assert "prompt_extend" in warning_text
    else:
        assert "prompt_extend" not in warning_text


@pytest.mark.asyncio
async def test_invalid_output_format_falls_back_with_warning() -> None:
    with patch.object(sensenova_module, "logger") as mock_logger:
        request = await _build(
            "sensenova-u1.6-lite",
            settings={"output_format": "bmp"},
        )

    assert request.payload["output_format"] == "png"
    assert "output_format" in _call_strings(mock_logger)


@pytest.mark.parametrize("output_format", ["png", "jpeg", "webp"])
@pytest.mark.asyncio
async def test_supported_output_formats_are_forwarded(output_format: str) -> None:
    request = await _build(
        "sensenova-u1.6-lite",
        settings={"output_format": output_format},
    )
    assert request.payload["output_format"] == output_format


@pytest.mark.asyncio
async def test_reference_images_are_limited_to_five() -> None:
    refs = [f"https://example.com/{index}.png" for index in range(7)]
    request = await _build("sensenova-u1.6-lite", refs=refs)
    assert request.payload["images"] == [{"image_url": ref} for ref in refs[:5]]


@pytest.mark.parametrize(
    ("api_base", "expected"),
    [
        ("", "https://token.sensenova.cn/v1/images/generations"),
        (
            "https://token.sensenova.cn/v1",
            "https://token.sensenova.cn/v1/images/generations",
        ),
        (
            "https://token.sensetime.com/api/v1",
            "https://token.sensetime.com/api/v1/images/generations",
        ),
    ],
)
@pytest.mark.asyncio
async def test_api_base_v1_suffix_is_not_duplicated(
    api_base: str, expected: str
) -> None:
    request = await _build("sensenova-u1.6-lite", api_base=api_base)
    assert request.url == expected


def test_sensenova_schema_defaults_and_hints_are_current() -> None:
    schema_path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    settings = schema["provider_settings"]["items"]["provider_overrides"]
    items = settings["templates"]["sensenova"]["items"]

    assert items["model"]["default"] == "sensenova-u1.6-lite"
    assert items["resolution"]["default"] == "1K"
    assert items["max_reference_images"]["default"] == 5
    assert items["api_base"]["default"] == "https://token.sensenova.cn"
    hints = [str(field.get("hint", "")).lower() for field in items.values()]
    assert all("sensenova-u1." not in hint for hint in hints)
    assert all("sensenova-u1-pro" not in hint for hint in hints)


@pytest.mark.parametrize("model", ["sensenova-u1.6-lite", "sensenova-u1-pro"])
def test_current_sensenova_models_declare_edit_parameters(model: str) -> None:
    candidate = _candidate(model)
    assert sensenova_edit_capability({"model": model}) is True
    capability = sensenova_capability(candidate)
    assert "watermark" in capability["parameters"]
    assert "output_format" in capability["parameters"]
    assert "watermark" in candidate_capability(candidate)["parameters"]


@pytest.mark.parametrize("model", ["sensenova-u1.5-lite", "sensenova-u1.5-fast"])
def test_removed_sensenova_models_do_not_declare_edit_parameters(model: str) -> None:
    candidate = _candidate(model)
    assert sensenova_edit_capability({"model": model}) is False
    capability = sensenova_capability(candidate)
    assert "watermark" not in capability["parameters"]
    assert "output_format" not in capability["parameters"]


def test_sensenova_reference_limit_uses_official_maximum() -> None:
    candidate = _candidate("sensenova-u1.6-lite", max_reference_images=10)
    assert candidate_reference_limit(candidate) == 5


@pytest.mark.parametrize(
    "resolution, aspect_ratio, expected_size",
    [
        ("1K", "3:1", "1728x576"),
        ("1K", "4:1", "1728x576"),
        ("1K", "8:1", "1728x576"),
        ("1K", "1:3", "576x1728"),
        ("1K", "1:4", "576x1728"),
        ("1K", "1:8", "576x1728"),
        ("1K", "21:9", "1568x672"),
        ("2K", "3:1", "3552x1184"),
        ("4K", "3:1", "4096x1376"),
    ],
)
def test_resolve_size_3to1_boundary_aligns_exactly(
    resolution: str, aspect_ratio: str, expected_size: str
) -> None:
    size = sensenova_module._resolve_size(
        resolution=resolution, aspect_ratio=aspect_ratio
    )
    assert size == expected_size


@pytest.mark.asyncio
async def test_sensenova_build_request_extreme_ratio_size_is_legal() -> None:
    wide = await _build("sensenova-u1.6-lite", resolution="1K", aspect_ratio="4:1")
    assert wide.payload["size"] == "1728x576"
    tall = await _build("sensenova-u1.6-lite", resolution="1K", aspect_ratio="1:4")
    assert tall.payload["size"] == "576x1728"

    for size in (wide.payload["size"], tall.payload["size"]):
        w, h = map(int, size.split("x"))
        assert w % 32 == 0 and h % 32 == 0
        assert 512 <= w <= 4096 and 512 <= h <= 4096
        assert w <= h * 3 and h <= w * 3
