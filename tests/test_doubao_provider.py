from __future__ import annotations

import base64
import importlib.util
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

from tl.api.doubao import DoubaoProvider
from tl.api_types import APIError, ApiRequestConfig


async def _prepare_payload(
    model: str,
    *,
    references: list[str] | None = None,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    doubao_settings: dict[str, Any] = {"endpoint_id": model}
    if settings:
        doubao_settings.update(settings)
    return await DoubaoProvider()._prepare_payload(
        client=object(),
        config=ApiRequestConfig(
            model=model,
            prompt="draw",
            api_type="doubao",
            reference_images=references,
            image_input_mode="auto",
        ),
        doubao_settings=doubao_settings,
    )


def _call_strings(calls: Any) -> list[str]:
    return [str(call.args) for call in calls]


class _FakeDoubaoClient:
    @staticmethod
    def _request_has_proxy(_request_config: ApiRequestConfig | None) -> bool:
        return False


def _encoded_image(image_format: str, color: tuple[int, int, int]) -> str:
    image = Image.new("RGB", (32, 32), color)
    buffer = BytesIO()
    image.save(buffer, format=image_format)
    return base64.b64encode(buffer.getvalue()).decode()


def _load_real_tl_utils() -> Any:
    source = Path(__file__).resolve().parents[1] / "tl" / "tl_utils.py"
    spec = importlib.util.spec_from_file_location("tl._doubao_test_utils", source)
    assert spec and spec.loader
    utils = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(utils)
    return utils


_REAL_TL_UTILS = _load_real_tl_utils()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("background", "output_format", "expected_format", "adjusts_format"),
    [
        ("transparent", "jpeg", "png", True),
        ("transparent", "png", "png", False),
        ("auto", "jpeg", "jpeg", False),
        ("opaque", "jpeg", "jpeg", False),
    ],
)
async def test_seedream_5_5_background_controls_output_format(
    background: str,
    output_format: str,
    expected_format: str,
    adjusts_format: bool,
) -> None:
    with patch("tl.api.doubao.logger") as logger:
        payload = await _prepare_payload(
            "doubao-seedream-5-5-261028",
            settings={"background": background, "output_format": output_format},
        )

    assert payload["background"] == background
    assert payload["output_format"] == expected_format
    warnings = _call_strings(logger.warning.call_args_list)
    format_warnings = [message for message in warnings if "自动调整为 png" in message]
    assert bool(format_warnings) is adjusts_format


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    [
        "doubao-seedream-5-0-pro-260628",
        "doubao-seedream-5-0-flash-260915",
    ],
)
async def test_seedream_5_pro_and_flash_reject_text_to_image_transparency(
    model: str,
) -> None:
    with patch("tl.api.doubao.logger") as logger:
        payload = await _prepare_payload(
            model,
            settings={"background": "transparent", "output_format": "jpeg"},
        )

    assert payload["background"] == "opaque"
    assert payload["output_format"] == "jpeg"
    warnings = _call_strings(logger.warning.call_args_list)
    assert any("不支持文生透明背景" in message for message in warnings)
    assert not any("自动调整为 png" in message for message in warnings)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    [
        "doubao-seedream-5-0-pro-260628",
        "doubao-seedream-5-0-flash-260915",
    ],
)
async def test_seedream_5_pro_and_flash_limit_transparent_edits_to_one_reference(
    model: str,
) -> None:
    references = [
        "https://example.test/ref-1.png",
        "https://example.test/ref-2.png",
        "https://example.test/ref-3.png",
    ]
    with patch("tl.api.doubao.logger") as logger:
        payload = await _prepare_payload(
            model,
            references=references,
            settings={"background": "transparent", "output_format": "jpeg"},
        )

    assert payload["image"] == references[0]
    assert payload["background"] == "transparent"
    assert payload["output_format"] == "png"
    info_messages = _call_strings(logger.info.call_args_list)
    assert any(
        "透明背景图生图仅使用 1 张参考图" in message for message in info_messages
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    [
        "doubao-seedream-5-0-pro-260628",
        "doubao-seedream-5-0-flash-260915",
    ],
)
async def test_layer_decomposition_keeps_priority_over_transparent_reference_limit(
    model: str,
) -> None:
    references = ["https://example.test/ref-1.png"]
    with patch("tl.api.doubao.logger") as logger:
        payload = await _prepare_payload(
            model,
            references=references,
            settings={
                "background": "transparent",
                "output_format": "jpeg",
                "layer_decomposition": True,
            },
        )

    assert payload["layer_decomposition"] is True
    assert payload["image"] == references[0]
    assert payload["background"] == "transparent"
    assert payload["output_format"] == "png"
    info_messages = _call_strings(logger.info.call_args_list)
    assert any("图层拆分已启用" in message for message in info_messages)
    assert not any(
        "透明背景图生图仅使用 1 张参考图" in message for message in info_messages
    )


@pytest.mark.asyncio
async def test_seedream_5_pro_opaque_edit_keeps_three_references() -> None:
    references = [
        "https://example.test/ref-1.png",
        "https://example.test/ref-2.png",
        "https://example.test/ref-3.png",
    ]
    payload = await _prepare_payload(
        "doubao-seedream-5-0-pro-260628",
        references=references,
        settings={"output_format": "jpeg"},
    )

    assert "background" not in payload
    assert isinstance(payload["image"], list)
    assert len(payload["image"]) == 3


@pytest.mark.asyncio
async def test_seedream_5_5_transparent_edit_keeps_three_references() -> None:
    references = [
        "https://example.test/ref-1.png",
        "https://example.test/ref-2.png",
        "https://example.test/ref-3.png",
    ]
    with patch("tl.api.doubao.logger") as logger:
        payload = await _prepare_payload(
            "doubao-seedream-5-5-261028",
            references=references,
            settings={"background": "transparent", "output_format": "jpeg"},
        )

    assert isinstance(payload["image"], list)
    assert len(payload["image"]) == 3
    assert payload["background"] == "transparent"
    assert payload["output_format"] == "png"
    info_messages = _call_strings(logger.info.call_args_list)
    assert not any(
        "透明背景图生图仅使用 1 张参考图" in message for message in info_messages
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "size", "expected", "size_mode"),
    [
        pytest.param(
            "doubao-seedream-5-5-261028",
            "3840x2160",
            "3840x2160",
            "custom",
            id="5-5-max-pixels",
        ),
        pytest.param(
            "doubao-seedream-5-5-261028",
            "2880x2880",
            "2880x2880",
            "custom",
            id="5-5-square",
        ),
        pytest.param(
            "doubao-seedream-5-5-261028",
            "2048x2048",
            "2048x2048",
            "custom",
            id="5-5-above-preset",
        ),
        pytest.param(
            "doubao-seedream-5-5-261028",
            "4096x4096",
            "2K",
            "custom",
            id="5-5-too-many-pixels",
        ),
        pytest.param(
            "doubao-seedream-5-5-261028",
            "512x512",
            "2K",
            "custom",
            id="5-5-too-few-pixels",
        ),
        pytest.param(
            "doubao-seedream-5-5-261028",
            "9000x500",
            "2K",
            "custom",
            id="5-5-wide-ratio",
        ),
        pytest.param(
            "doubao-seedream-5-5-261028",
            "500x9000",
            "2K",
            "custom",
            id="5-5-tall-ratio",
        ),
        pytest.param(
            "doubao-seedream-5-0-pro-260628",
            "3840x2160",
            "2K",
            "custom",
            id="5-pro-too-many-pixels",
        ),
        pytest.param(
            "doubao-seedream-5-0-pro-260628",
            "2048x2048",
            "2048x2048",
            "custom",
            id="5-pro-valid",
        ),
        pytest.param(
            "doubao-seedream-5-0-flash-260915",
            "3840x2160",
            "2K",
            "custom",
            id="5-flash-too-many-pixels",
        ),
        pytest.param(
            "doubao-seedream-5-0-flash-260915",
            "2048x2048",
            "2048x2048",
            "custom",
            id="5-flash-valid",
        ),
        pytest.param(
            "doubao-seedream-4-0-260415",
            "4096x4096",
            "4096x4096",
            "custom",
            id="4-0-max-pixels",
        ),
        pytest.param(
            "custom-seedream-proxy",
            "4096x4096",
            "4096x4096",
            "custom",
            id="unknown-family-keeps-透传",
        ),
        pytest.param(
            "doubao-seedream-5-5-261028",
            "4K",
            "2K",
            "preset",
            id="5-5-unsupported-preset",
        ),
        pytest.param(
            "doubao-seedream-5-5-261028",
            "1.5K",
            "1.5K",
            "preset",
            id="5-5-supported-preset",
        ),
    ],
)
async def test_seedream_resolution_rules(
    model: str,
    size: str,
    expected: str,
    size_mode: str,
) -> None:
    settings: dict[str, Any] = {"size_mode": size_mode}
    if size_mode == "custom":
        settings["custom_size"] = size
    else:
        settings["size"] = size

    with patch("tl.api.doubao.logger") as logger:
        payload = await _prepare_payload(model, settings=settings)

    assert payload["size"] == expected
    messages = _call_strings(logger.warning.call_args_list)
    if size_mode == "custom" and expected == "2K":
        assert any("超出官方像素或宽高比范围" in message for message in messages)
    if size_mode == "preset" and size == "4K":
        assert any("不支持 size" in message for message in messages)


@pytest.mark.asyncio
async def test_parse_response_logs_ocr_without_changing_result_text() -> None:
    response_data = {
        "data": [
            {
                "b64_json": "AAAA",
                "text_recognition": {
                    "text": "圣诞快乐",
                    "lines": [{"bbox": [1, 2, 3, 4]}],
                },
            },
            {"b64_json": "BBBB"},
            {"b64_json": "CCCC", "text_recognition": {"text": "Layer 3"}},
        ]
    }
    with (
        patch("tl.api.doubao.save_base64_image", new_callable=AsyncMock) as save_image,
        patch("tl.api.doubao.logger") as logger,
    ):
        save_image.return_value = "/tmp/fake_layer.png"
        result = await DoubaoProvider().parse_response(
            client=object(), response_data=response_data, session=None
        )

    image_urls, image_paths, text_content, thought_signature = result
    assert len(image_urls) == 3
    assert len(image_paths) == 3
    assert text_content is None
    assert thought_signature is None
    ocr_logs = [
        call for call in logger.info.call_args_list if "富文本 OCR" in str(call.args)
    ]
    assert len(ocr_logs) == 2
    assert "圣诞快乐" in str(ocr_logs[0].args)
    assert "Layer 3" in str(ocr_logs[1].args)


@pytest.mark.asyncio
async def test_parse_response_without_ocr_does_not_log_ocr_summary() -> None:
    with (
        patch("tl.api.doubao.save_base64_image", new_callable=AsyncMock) as save_image,
        patch("tl.api.doubao.logger") as logger,
    ):
        save_image.return_value = "/tmp/fake_layer.png"
        await DoubaoProvider().parse_response(
            client=object(),
            response_data={"data": [{"b64_json": "AAAA"}]},
            session=None,
        )

    assert not any(
        "富文本 OCR" in str(call.args) for call in logger.info.call_args_list
    )


@pytest.mark.asyncio
async def test_parse_response_truncates_long_ocr_summary() -> None:
    with (
        patch("tl.api.doubao.save_base64_image", new_callable=AsyncMock) as save_image,
        patch("tl.api.doubao.logger") as logger,
    ):
        save_image.return_value = "/tmp/fake_layer.png"
        await DoubaoProvider().parse_response(
            client=object(),
            response_data={
                "data": [
                    {
                        "b64_json": "AAAA",
                        "text_recognition": {"text": "长" * 6000},
                    }
                ]
            },
            session=None,
        )

    ocr_logs = [
        call for call in logger.info.call_args_list if "富文本 OCR" in str(call.args)
    ]
    assert len(ocr_logs) == 1
    ocr_text = str(ocr_logs[0].args[-1])
    assert len(ocr_text) <= 4010
    assert ocr_text.endswith("...")


@pytest.mark.asyncio
async def test_parse_response_skips_ocr_for_item_errors() -> None:
    with patch("tl.api.doubao.logger") as logger:
        with pytest.raises(APIError):
            await DoubaoProvider().parse_response(
                client=object(),
                response_data={
                    "data": [
                        {
                            "error": {"code": "X", "message": "bad"},
                            "text_recognition": {"text": "不应记录"},
                        }
                    ]
                },
                session=None,
            )

    assert not any(
        "富文本 OCR" in str(call.args) for call in logger.info.call_args_list
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    [
        "doubao-seedream-5-0-pro-260628",
        "doubao-seedream-5-0-flash-260915",
    ],
)
async def test_seedream_5_transparent_falls_back_when_references_are_invalid(
    model: str,
) -> None:
    with (
        patch(
            "tl.api.doubao.reference_data_uri",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch("tl.api.doubao.logger") as logger,
    ):
        payload = await _prepare_payload(
            model,
            references=["https://example.com/bad.png"],
            settings={"background": "transparent", "output_format": "jpeg"},
        )

    assert not payload.get("image")
    assert payload["background"] == "opaque"
    assert payload["output_format"] == "jpeg"
    warnings = _call_strings(logger.warning.call_args_list)
    assert any("不支持文生透明背景" in message for message in warnings)


@pytest.mark.asyncio
async def test_seedream_5_transparent_does_not_read_beyond_reference_cap() -> None:
    async def fake_reference_data_uri(
        client: Any,
        config: ApiRequestConfig,
        image_str: str,
        **kwargs: Any,
    ) -> str | None:
        if "second" in image_str:
            raise APIError(
                "force_base64 decode failed",
                None,
                "APIError",
                "InvalidImage",
                retryable=False,
            )
        return None

    with (
        patch(
            "tl.api.doubao.reference_data_uri",
            new_callable=AsyncMock,
            side_effect=fake_reference_data_uri,
        ),
        patch("tl.api.doubao.logger") as logger,
    ):
        payload = await _prepare_payload(
            "doubao-seedream-5-0-pro-260628",
            references=[
                "https://example.com/first-bad.png",
                "https://example.com/second.png",
            ],
            settings={"background": "transparent", "output_format": "jpeg"},
        )

    assert not payload.get("image")
    assert payload["background"] == "opaque"
    assert payload["output_format"] == "jpeg"
    warnings = _call_strings(logger.warning.call_args_list)
    assert any("不支持文生透明背景" in message for message in warnings)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("image_format", "expected_format", "expected_suffixes", "color"),
    [
        ("PNG", "PNG", (".png",), (200, 10, 10)),
        ("JPEG", "JPEG", (".jpg", ".jpeg"), (10, 20, 200)),
    ],
)
async def test_parse_response_uses_actual_b64_image_format(
    tmp_path: Path,
    image_format: str,
    expected_format: str,
    expected_suffixes: tuple[str, ...],
    color: tuple[int, int, int],
) -> None:
    request_config = ApiRequestConfig(
        model="doubao-seedream-5-5-261028",
        prompt="draw",
        api_type="doubao",
        image_input_mode="auto",
        provider_settings={"output_format": "jpeg"},
    )
    with (
        patch.object(_REAL_TL_UTILS, "_image_save_dir", return_value=tmp_path),
        patch("tl.api.doubao.save_base64_image", _REAL_TL_UTILS.save_base64_image),
    ):
        _, image_paths, _, _ = await DoubaoProvider().parse_response(
            client=_FakeDoubaoClient(),
            response_data={"data": [{"b64_json": _encoded_image(image_format, color)}]},
            session=None,
            is_retry=True,
            request_config=request_config,
        )

    assert len(image_paths) == 1
    image_path = Path(image_paths[0])
    assert image_path.exists()
    assert image_path.suffix.lower() in expected_suffixes
    with Image.open(image_path) as image:
        assert image.format == expected_format


@pytest.mark.asyncio
async def test_transparent_payload_and_b64_response_preserve_settings_and_suffix(
    tmp_path: Path,
) -> None:
    settings = {
        "endpoint_id": "doubao-seedream-5-5-261028",
        "background": "transparent",
        "output_format": "jpeg",
    }
    original_settings = dict(settings)
    request_config = ApiRequestConfig(
        model="doubao-seedream-5-5-261028",
        prompt="draw",
        api_type="doubao",
        image_input_mode="auto",
        provider_settings=settings,
    )
    provider = DoubaoProvider()
    payload = await provider._prepare_payload(
        client=object(),
        config=request_config,
        doubao_settings=settings,
        is_retry=True,
    )

    assert payload["background"] == "transparent"
    assert payload["output_format"] == "png"
    assert settings == original_settings
    assert request_config.provider_settings == original_settings

    with (
        patch.object(_REAL_TL_UTILS, "_image_save_dir", return_value=tmp_path),
        patch("tl.api.doubao.save_base64_image", _REAL_TL_UTILS.save_base64_image),
    ):
        _, image_paths, _, _ = await provider.parse_response(
            client=_FakeDoubaoClient(),
            response_data={
                "data": [{"b64_json": _encoded_image("PNG", (30, 180, 90))}]
            },
            session=None,
            is_retry=True,
            request_config=request_config,
        )

    assert len(image_paths) == 1
    image_path = Path(image_paths[0])
    assert image_path.suffix.lower() == ".png"
    with Image.open(image_path) as image:
        assert image.format == "PNG"
    assert settings == original_settings
    assert request_config.provider_settings == original_settings


@pytest.mark.asyncio
async def test_parse_response_redacts_sensitive_ocr_values() -> None:
    ocr_info = {
        "text": (
            "联系 Authorization: Bearer sk-live-secret9999 或访问 "
            "https://example.com/a.png?token=tok_secret_456&"
            "X-Tos-Signature=abc123sign 以及普通文字圣诞快乐"
        ),
        "api_key": "AKIA_SECRET_KEY_789",
    }
    with (
        patch("tl.api.doubao.save_base64_image", new_callable=AsyncMock) as save_image,
        patch("tl.api.doubao.logger") as logger,
    ):
        save_image.return_value = "/tmp/fake.png"
        await DoubaoProvider().parse_response(
            client=_FakeDoubaoClient(),
            response_data={
                "data": [{"b64_json": "AAAA", "text_recognition": ocr_info}]
            },
            session=None,
        )

    ocr_logs = [
        call for call in logger.info.call_args_list if "富文本 OCR" in str(call.args)
    ]
    assert len(ocr_logs) == 1
    log_text = " ".join(str(part) for part in ocr_logs[0].args)
    for secret in (
        "sk-live-secret9999",
        "tok_secret_456",
        "abc123sign",
        "AKIA_SECRET_KEY_789",
    ):
        assert secret not in log_text
    assert "圣诞快乐" in log_text
    assert "***" in log_text


@pytest.mark.asyncio
@pytest.mark.parametrize("ocr_info", [None, {}, [], ""])
async def test_parse_response_ignores_empty_ocr_values(ocr_info: Any) -> None:
    with (
        patch("tl.api.doubao.save_base64_image", new_callable=AsyncMock) as save_image,
        patch("tl.api.doubao.logger") as logger,
    ):
        save_image.return_value = "/tmp/fake.png"
        await DoubaoProvider().parse_response(
            client=_FakeDoubaoClient(),
            response_data={
                "data": [{"b64_json": "AAAA", "text_recognition": ocr_info}]
            },
            session=None,
        )

    assert not any(
        "富文本 OCR" in str(call.args) for call in logger.info.call_args_list
    )
