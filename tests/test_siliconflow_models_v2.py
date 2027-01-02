"""SiliconFlow 当前模型族、参考图协议与 Studio 能力测试。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import tl.api.siliconflow as siliconflow
from tl.api.siliconflow import SiliconFlowProvider
from tl.api_types import APIError, ApiRequestConfig
from tl.provider_capabilities import candidate_reference_limit, siliconflow_capability
from tl.provider_hooks import siliconflow_edit_capability

_DATA_URI = "data:image/png;base64,QUJD"
MOSS_SIZES = {
    "1:1": "1024x1024",
    "2:3": "832x1216",
    "3:2": "1216x832",
    "3:4": "896x1152",
    "4:3": "1152x896",
    "9:16": "768x1344",
    "16:9": "1344x768",
    "21:9": "1568x672",
}
U16_SIZES = {
    "1:1": "2048x2048",
    "16:9": "2720x1536",
    "9:16": "1536x2720",
    "3:2": "2496x1664",
    "2:3": "1664x2496",
    "4:3": "2336x1760",
    "3:4": "1760x2336",
}


def _config(
    model: str,
    *,
    resolution: str = "1K",
    aspect_ratio: str = "1:1",
    refs: list[str] | None = None,
    settings: dict[str, object] | None = None,
    suppress_resolution: bool = False,
    image_input_mode: str = "force_base64",
) -> ApiRequestConfig:
    provider_settings: dict[str, object] = {"model": model}
    provider_settings.update(settings or {})
    return ApiRequestConfig(
        model="",
        prompt="画一只猫",
        api_type="siliconflow",
        api_key="test-key",
        resolution=resolution,
        aspect_ratio=aspect_ratio,
        reference_images=refs,
        provider_settings=provider_settings,
        suppress_resolution=suppress_resolution,
        image_input_mode=image_input_mode,
    )


async def _payload(model: str, **kwargs: object) -> dict[str, object]:
    request = await SiliconFlowProvider().build_request(
        client=object(), config=_config(model, **kwargs)
    )
    return request.payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "input_count", "expected"),
    [
        ("sensenova/SenseNova-U1.6-8B-MoT", 6, 4),
        ("sensenova/SenseNova-U1.6-8B-MoT", 2, 2),
        ("Qwen/Qwen-Image-Edit-2509", 5, 3),
        ("Qwen/Qwen-Image-Edit", 3, 1),
        ("Kwai-Kolors/Kolors", 3, 1),
    ],
)
async def test_reference_images_use_objects_and_model_caps(
    model: str, input_count: int, expected: int
) -> None:
    payload = await _payload(
        model,
        refs=[_DATA_URI] * input_count,
        settings={"max_reference_images": 99},
    )
    assert len(payload["images"]) == expected
    assert all(item == {"url": _DATA_URI} for item in payload["images"])
    assert all(key not in payload for key in ("image", "image2", "image3"))


@pytest.mark.asyncio
async def test_reference_images_respect_smaller_explicit_cap() -> None:
    payload = await _payload(
        "sensenova/SenseNova-U1.6-8B-MoT",
        refs=[_DATA_URI] * 4,
        settings={"max_reference_images": 2},
    )
    assert len(payload["images"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    [
        "Qwen/Qwen-Image",
        "Tongyi-MAI/Z-Image",
        "Tongyi-MAI/Z-Image-Turbo",
        "OpenMOSS-Team/MOSS-Image",
        "foo/bar-edit",
    ],
)
async def test_text_models_reject_reference_images(model: str) -> None:
    with pytest.raises(APIError) as exc_info:
        await _payload(model, refs=[_DATA_URI])
    assert exc_info.value.error_type == "invalid_reference_image"
    assert exc_info.value.retryable is False


@pytest.mark.asyncio
@pytest.mark.parametrize("aspect_ratio, expected", sorted(MOSS_SIZES.items()))
async def test_moss_exact_aspect_ratios_use_official_sizes(
    aspect_ratio: str, expected: str
) -> None:
    payload = await _payload(
        "OpenMOSS-Team/MOSS-Image", aspect_ratio=aspect_ratio, resolution="1K"
    )
    assert payload["image_size"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("resolution", ["1K", "2K"])
@pytest.mark.parametrize("aspect_ratio", ["4:5", "5:4", "2:1", "1:2", "3:1"])
async def test_moss_nonstandard_ratios_stay_in_official_sizes(
    resolution: str, aspect_ratio: str
) -> None:
    payload = await _payload(
        "OpenMOSS-Team/MOSS-Image",
        resolution=resolution,
        aspect_ratio=aspect_ratio,
    )
    assert "image_size" in payload
    assert payload["image_size"] in set(MOSS_SIZES.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("aspect_ratio, expected", sorted(U16_SIZES.items()))
async def test_sensenova_u16_exact_aspect_ratios_use_official_sizes(
    aspect_ratio: str, expected: str
) -> None:
    payload = await _payload(
        "sensenova/SenseNova-U1.6-8B-MoT",
        aspect_ratio=aspect_ratio,
        resolution="2K",
    )
    assert payload["image_size"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("resolution", ["1K", "2K"])
@pytest.mark.parametrize("aspect_ratio", ["21:9", "4:5", "9:20", "2:1"])
async def test_sensenova_u16_nonstandard_ratios_stay_in_official_sizes(
    resolution: str, aspect_ratio: str
) -> None:
    payload = await _payload(
        "sensenova/SenseNova-U1.6-8B-MoT",
        resolution=resolution,
        aspect_ratio=aspect_ratio,
    )
    assert "image_size" in payload
    assert payload["image_size"] in set(U16_SIZES.values())


@pytest.mark.asyncio
async def test_z_image_uses_1k_square_and_2k_bounded_dimensions() -> None:
    square = await _payload("Tongyi-MAI/Z-Image", aspect_ratio="1:1")
    assert square["image_size"] == "1024x1024"

    wide = await _payload("Tongyi-MAI/Z-Image", resolution="2K", aspect_ratio="16:9")
    width, height = (int(value) for value in str(wide["image_size"]).split("x"))
    assert 512 <= width <= 2048
    assert 512 <= height <= 2048
    assert width % 8 == 0
    assert height % 8 == 0


@pytest.mark.asyncio
async def test_z_image_turbo_suppress_resolution_omits_image_size() -> None:
    payload = await _payload(
        "Tongyi-MAI/Z-Image-Turbo",
        resolution="2K",
        aspect_ratio="16:9",
        suppress_resolution=True,
    )
    assert "image_size" not in payload


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["Qwen/Qwen-Image-Edit", "Qwen/Qwen-Image-Edit-2509"])
async def test_qwen_edit_never_sends_image_size(model: str) -> None:
    payload = await _payload(model, resolution="2K")
    assert "image_size" not in payload


@pytest.mark.asyncio
async def test_existing_kolors_and_qwen_image_presets_remain_unchanged() -> None:
    kolors_1k = await _payload(
        "Kwai-Kolors/Kolors", resolution="1K", aspect_ratio="3:4"
    )
    kolors_2k = await _payload(
        "Kwai-Kolors/Kolors", resolution="2K", aspect_ratio="3:4"
    )
    kolors_square = await _payload("Kwai-Kolors/Kolors", aspect_ratio="1:1")
    qwen_wide = await _payload("Qwen/Qwen-Image", aspect_ratio="16:9")
    assert kolors_1k["image_size"] == "768x1024"
    assert kolors_2k["image_size"] == "960x1280"
    assert kolors_square["image_size"] == "1024x1024"
    assert qwen_wide["image_size"] == "1664x928"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "should_send"),
    [
        ("Tongyi-MAI/Z-Image-Turbo", False),
        ("Tongyi-MAI/Z-Image", True),
        ("OpenMOSS-Team/MOSS-Image", True),
        ("sensenova/SenseNova-U1.6-8B-MoT", True),
        ("Qwen/Qwen-Image", True),
        ("Kwai-Kolors/Kolors", True),
    ],
)
async def test_negative_prompt_is_gated_by_model_family(
    model: str, should_send: bool
) -> None:
    payload = await _payload(model, settings={"negative_prompt": "blurry"})
    if should_send:
        assert payload["negative_prompt"] == "blurry"
    else:
        assert "negative_prompt" not in payload


def _candidate(model: str, configured: int = 10) -> SimpleNamespace:
    supports_edit = siliconflow_edit_capability({"model": model})
    return SimpleNamespace(
        id="siliconflow#1",
        api_type="siliconflow",
        model=model,
        settings={"model": model, "max_reference_images": configured},
        supports_image_edit=supports_edit,
    )


@pytest.mark.parametrize(
    ("model", "supports_edit"),
    [
        ("Kwai-Kolors/Kolors", True),
        ("Qwen/Qwen-Image-Edit", True),
        ("Qwen/Qwen-Image-Edit-2509", True),
        ("sensenova/SenseNova-U1.6-8B-MoT", True),
        ("Qwen/Qwen-Image", False),
        ("Tongyi-MAI/Z-Image", False),
        ("Tongyi-MAI/Z-Image-Turbo", False),
        ("OpenMOSS-Team/MOSS-Image", False),
    ],
)
def test_edit_capability_and_generation_mode_match_model_family(
    model: str, supports_edit: bool
) -> None:
    candidate = _candidate(model)
    assert candidate.supports_image_edit is supports_edit
    profile = siliconflow_capability(candidate)
    assert ("image_to_image" in profile["generation_modes"]) is supports_edit


def test_model_specific_capability_profiles() -> None:
    turbo = siliconflow_capability(_candidate("Tongyi-MAI/Z-Image-Turbo"))
    assert "negative_prompt" not in turbo["parameters"]
    assert "negative_prompt" not in turbo["request_setting_map"]
    assert turbo.get("unsupported_settings") == {"negative_prompt"}

    moss = siliconflow_capability(_candidate("OpenMOSS-Team/MOSS-Image"))
    assert set(moss["parameters"]["aspect_ratio"]["enum"]) == set(MOSS_SIZES)
    assert "4:5" not in moss["parameters"]["aspect_ratio"]["enum"]

    u16 = siliconflow_capability(_candidate("sensenova/SenseNova-U1.6-8B-MoT"))
    assert u16["parameters"]["aspect_ratio"]["enum"] == list(U16_SIZES)

    qwen = siliconflow_capability(_candidate("Qwen/Qwen-Image"))
    assert "negative_prompt" in qwen["parameters"]


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("sensenova/SenseNova-U1.6-8B-MoT", 4),
        ("Qwen/Qwen-Image-Edit-2509", 3),
        ("Qwen/Qwen-Image-Edit", 1),
        ("Kwai-Kolors/Kolors", 1),
        ("Tongyi-MAI/Z-Image", 0),
        ("OpenMOSS-Team/MOSS-Image", 0),
    ],
)
def test_candidate_reference_limit_matches_provider_cap(
    model: str, expected: int
) -> None:
    assert candidate_reference_limit(_candidate(model)) == expected


def test_siliconflow_schema_defaults_and_hints() -> None:
    schema = json.loads(
        (Path(__file__).parents[1] / "_conf_schema.json").read_text(encoding="utf-8")
    )
    items = schema["provider_settings"]["items"]["provider_overrides"]["templates"][
        "siliconflow"
    ]["items"]
    assert items["model"]["default"] == "Qwen/Qwen-Image"
    assert items["max_reference_images"]["default"] == 4
    assert all(
        model_name not in items[field]["hint"]
        for field in ("model", "max_reference_images")
        for model_name in ("Qwen", "U1.6", "MOSS")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "aspect_ratio", "expected_size"),
    [
        ("sensenova/SenseNova-U1.6-8B-MoT", "16:9", "2720x1536"),
        ("sensenova/SenseNova-U1.6-8B-MoT", None, None),
        ("OpenMOSS-Team/MOSS-Image", "4:3", "1152x896"),
        ("OpenMOSS-Team/MOSS-Image", None, None),
    ],
)
async def test_whitelist_models_still_send_required_size_when_suppress_resolution(
    model: str, aspect_ratio: str | None, expected_size: str | None
) -> None:
    payload = await _payload(
        model,
        aspect_ratio=aspect_ratio,
        suppress_resolution=True,
    )
    assert "image_size" in payload
    if expected_size is not None:
        assert payload["image_size"] == expected_size
    else:
        sizes = U16_SIZES if "U1.6" in model else MOSS_SIZES
        assert payload["image_size"] in set(sizes.values())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    [
        "Kwai-Kolors/Kolors",
        "Tongyi-MAI/Z-Image",
        "Tongyi-MAI/Z-Image-Turbo",
        "Qwen/Qwen-Image",
    ],
)
async def test_suppress_resolution_still_omits_size_for_non_whitelist_models(
    model: str,
) -> None:
    payload = await _payload(model, suppress_resolution=True)
    assert "image_size" not in payload


@pytest.mark.asyncio
async def test_qwen_edit_with_reference_still_omits_size() -> None:
    payload = await _payload(
        "Qwen/Qwen-Image-Edit-2509",
        refs=[_DATA_URI],
        suppress_resolution=False,
    )
    assert "image_size" not in payload


def _png_data_uri(width: int, height: int, color: str = "red") -> str:
    import base64
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


@pytest.mark.asyncio
async def test_preserve_size_edit_uses_reference_image_ratio_for_u16() -> None:
    model = "sensenova/SenseNova-U1.6-8B-MoT"
    wide = _png_data_uri(1600, 900)
    tall = _png_data_uri(900, 1600)
    wide_payload = await _payload(
        model, refs=[wide], suppress_resolution=True, aspect_ratio=None
    )
    tall_payload = await _payload(
        model, refs=[tall], suppress_resolution=True, aspect_ratio=None
    )
    assert wide_payload["image_size"] == "2720x1536"
    assert wide_payload["images"] == [{"url": wide}]
    assert tall_payload["image_size"] == "1536x2720"
    assert tall_payload["images"] == [{"url": tall}]


@pytest.mark.asyncio
async def test_probe_reference_ratio_reads_local_file_and_prefers_explicit_ratio(
    tmp_path: Path,
) -> None:
    from PIL import Image

    path = tmp_path / "ref.png"
    Image.new("RGB", (1600, 900), "red").save(path, format="PNG")
    assert siliconflow._probe_reference_ratio([str(path)]) == "1600:900"
    assert siliconflow._probe_reference_ratio(["https://example.com/a.png"]) is None

    model = "sensenova/SenseNova-U1.6-8B-MoT"
    explicit = await _payload(
        model,
        refs=[_png_data_uri(1600, 900)],
        suppress_resolution=True,
        aspect_ratio="4:3",
    )
    assert explicit["image_size"] == "2336x1760"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refs",
    [
        ["https://example.com/nonexistent-probe-should-not-fetch.png"],
        ["data:image/png;base64,!!!not-valid-base64!!!"],
    ],
)
async def test_preserve_size_edit_falls_back_on_unprobeable_reference(
    refs: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def fail_request(*args: object, **kwargs: object) -> None:
        calls.append("request")
        raise AssertionError("reference ratio probing must not fetch remote URLs")

    monkeypatch.setattr("aiohttp.ClientSession.request", fail_request)
    monkeypatch.setattr("aiohttp.ClientSession.get", fail_request)
    payload = await _payload(
        "sensenova/SenseNova-U1.6-8B-MoT",
        refs=refs,
        image_input_mode="url",
        suppress_resolution=True,
        aspect_ratio=None,
    )
    assert payload["image_size"] == "2048x2048"
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "expected_size"),
    [
        ("sensenova/SenseNova-U1.6-8B-MoT", "2048x2048"),
        ("OpenMOSS-Team/MOSS-Image", "1024x1024"),
    ],
)
async def test_whitelist_size_defaults_when_no_reference(
    model: str, expected_size: str
) -> None:
    for refs in (None, []):
        payload = await _payload(
            model,
            refs=refs,
            suppress_resolution=True,
            aspect_ratio=None,
        )
        assert payload["image_size"] == expected_size
        assert "images" not in payload


def _jpeg_data_uri_with_exif_orientation(
    width: int, height: int, orientation: int
) -> str:
    import base64
    from io import BytesIO

    from PIL import Image

    exif = Image.Exif()
    exif[0x0112] = orientation
    buf = BytesIO()
    Image.new("RGB", (width, height), "blue").save(buf, format="JPEG", exif=exif)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


@pytest.mark.asyncio
async def test_probe_reference_ratio_respects_exif_orientation_for_u16() -> None:
    # 存储像素横向 1600x900，EXIF orientation=6 表示顺时针旋转 90° 后显示为 900x1600 竖图
    portrait_by_exif = _jpeg_data_uri_with_exif_orientation(1600, 900, 6)
    assert siliconflow._probe_reference_ratio([portrait_by_exif]) == "900:1600"

    payload = await _payload(
        "sensenova/SenseNova-U1.6-8B-MoT",
        refs=[portrait_by_exif],
        suppress_resolution=True,
        aspect_ratio=None,
    )
    assert payload["image_size"] == "1536x2720"
    assert payload["images"] == [{"url": portrait_by_exif}]


@pytest.mark.asyncio
async def test_probe_reference_ratio_exif_normal_or_landscape_orientation() -> None:
    # orientation=1（正常无旋转）仍返回原始宽高
    normal_landscape = _jpeg_data_uri_with_exif_orientation(1600, 900, 1)
    assert siliconflow._probe_reference_ratio([normal_landscape]) == "1600:900"
    # orientation=3（180° 翻转，不交换宽高）仍返回横向比例
    rotated_180 = _jpeg_data_uri_with_exif_orientation(1600, 900, 3)
    assert siliconflow._probe_reference_ratio([rotated_180]) == "1600:900"
