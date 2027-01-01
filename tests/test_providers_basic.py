from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from tl.api.agnes_ai import AgnesAIProvider
from tl.api.doubao import DoubaoProvider
from tl.api.gemini_interactions import GeminiInteractionsProvider
from tl.api.google import GoogleProvider
from tl.api.minimax import MiniMaxProvider
from tl.api.senseaudio import DEFAULT_MODEL as SENSEAUDIO_DEFAULT_MODEL
from tl.api.senseaudio import SenseAudioProvider
from tl.api.sensenova import _resolve_u15_size
from tl.api_types import APIError, ApiRequestConfig
from tl.plugin_config import ProviderCandidate
from tl.provider_capabilities import candidate_capability, candidate_reference_limit
from tl.provider_hooks import (
    DOUBAO_SEQUENTIAL_IMAGES_MAX,
    DOUBAO_SEQUENTIAL_IMAGES_MIN,
    normalize_doubao_settings,
)
from tl.studio_parameters import generation_fields


class _BaseFakeClient:
    def __init__(self) -> None:
        self.normalized: list[tuple[str, str]] = []
        self.downloaded: list[str] = []

    async def _normalize_reference_image_input(
        self, image_input: str, *, image_input_mode: str = "force_base64"
    ) -> tuple[str, str]:
        self.normalized.append((image_input, image_input_mode))
        return "image/png", "BASE64DATA"

    def _request_has_proxy(self, request_config: Any) -> bool:
        return False

    def _request_http_proxy(self, request_config: Any) -> None:
        return None

    async def _download_image(
        self,
        url: str,
        session: Any,
        use_cache: bool = False,
        proxy: Any = None,
        request_config: Any = None,
    ) -> tuple[str | None, str]:
        self.downloaded.append(url)
        return None, f"/tmp/dl_{len(self.downloaded)}.png"

    async def _process_reference_image(
        self, image_input: str, idx: int, mode: str
    ) -> tuple[str, str, bool]:
        return "image/png", image_input, False

    def _validate_b64_with_fallback(
        self, data: str, context: str = ""
    ) -> tuple[str, bool]:
        return data, True

    def _ensure_mime_type(self, mime: str | None) -> str:
        return mime or "image/png"

    def _find_image_urls_in_text(self, text: str) -> list[str]:
        return []


@pytest.mark.asyncio
async def test_agnes_ai_custom_proxy_path_is_preserved() -> None:
    provider = AgnesAIProvider()
    config = ApiRequestConfig(
        model="agnes-image-2.1-flash",
        prompt="draw a cat",
        api_type="agnes_ai",
        api_key="test-key",
        provider_settings={
            "api_base": "https://my-proxy.com/custom/path/v1",
            "response_format": "url",
        },
    )
    request = await provider.build_request(client=_BaseFakeClient(), config=config)
    assert request.url == "https://my-proxy.com/custom/path/v1/images/generations"


@pytest.mark.asyncio
async def test_agnes_ai_default_model_is_25_flash() -> None:
    provider = AgnesAIProvider()
    config = ApiRequestConfig(
        model="",
        prompt="draw a cat",
        api_type="agnes_ai",
        api_key="test-key",
        resolution="1K",
        provider_settings={"response_format": "url"},
    )
    request = await provider.build_request(client=_BaseFakeClient(), config=config)
    assert request.payload["model"] == "agnes-image-2.5-flash"


@pytest.mark.asyncio
async def test_agnes_ai_3k_tier_and_wide_ratio_passthrough() -> None:
    provider = AgnesAIProvider()
    config = ApiRequestConfig(
        model="agnes-image-2.5-flash",
        prompt="draw a cat",
        api_type="agnes_ai",
        api_key="test-key",
        resolution="3K",
        aspect_ratio="21:9",
        provider_settings={"response_format": "url"},
    )
    request = await provider.build_request(client=_BaseFakeClient(), config=config)
    assert request.payload["size"] == "3K"
    assert request.payload["ratio"] == "21:9"


@pytest.mark.asyncio
async def test_doubao_seedream_5_pro_limits_reference_images_to_ten() -> None:
    references = [f"https://example.com/reference-{index}.png" for index in range(11)]
    payload = await DoubaoProvider()._prepare_payload(
        client=object(),
        config=ApiRequestConfig(
            model="doubao-seedream-5.0-pro",
            prompt="edit",
            api_type="doubao",
            reference_images=references,
            image_input_mode="auto",
        ),
        doubao_settings={"endpoint_id": "doubao-seedream-5.0-pro"},
    )
    assert isinstance(payload["image"], list)
    assert len(payload["image"]) == 10


@pytest.mark.asyncio
async def test_doubao_default_endpoint_mode_uses_official_path() -> None:
    request = await DoubaoProvider().build_request(
        client=object(),
        config=ApiRequestConfig(
            model="doubao-seedream-5-0-260128",
            prompt="draw",
            api_type="doubao",
            api_key="official-key",
            provider_settings={
                "api_base": "https://ark.cn-beijing.volces.com",
            },
        ),
    )
    assert request.url == "https://ark.cn-beijing.volces.com/api/v3/images/generations"


@pytest.mark.asyncio
async def test_doubao_plan_mode_reuses_existing_full_api_base() -> None:
    request = await DoubaoProvider().build_request(
        client=object(),
        config=ApiRequestConfig(
            model="doubao-seedream-5.0-lite",
            prompt="draw",
            api_type="doubao",
            api_key="agent-plan-key",
            provider_settings={
                "api_base": "https://ark.cn-beijing.volces.com/api/v3",
                "endpoint_mode": "plan",
            },
        ),
    )
    assert (
        request.url
        == "https://ark.cn-beijing.volces.com/api/plan/v3/images/generations"
    )


def test_doubao_normalizer_rejects_too_many_sequential_images() -> None:
    settings = {"sequential_max_images": str(DOUBAO_SEQUENTIAL_IMAGES_MAX + 1)}
    with pytest.raises(ValueError) as exc_info:
        normalize_doubao_settings(settings)
    message = str(exc_info.value)
    assert "sequential_max_images" in message
    assert "必须在" in message
    assert str(DOUBAO_SEQUENTIAL_IMAGES_MIN) in message
    assert str(DOUBAO_SEQUENTIAL_IMAGES_MAX) in message


def _make_google_config(**overrides: Any) -> ApiRequestConfig:
    kwargs: dict[str, Any] = {
        "model": "gemini-nano-banana-3",
        "prompt": "draw a cat",
        "api_type": "google",
        "api_key": "test-key",
        "resolution": "1K",
        "aspect_ratio": "1:1",
        "response_modalities": "IMAGE",
        "provider_settings": {},
    }
    kwargs.update(overrides)
    return ApiRequestConfig(**kwargs)


def _make_gemini_interactions_config(**overrides: Any) -> ApiRequestConfig:
    kwargs: dict[str, Any] = {
        "model": "",
        "prompt": "draw a cat",
        "api_type": "gemini_interactions",
        "api_key": "test-key",
        "resolution": "1K",
        "aspect_ratio": "1:1",
        "response_modalities": "IMAGE",
        "provider_settings": {"model": "gemini-3.1-flash-image"},
    }
    kwargs.update(overrides)
    return ApiRequestConfig(**kwargs)


@pytest.mark.asyncio
async def test_gemini_interactions_missing_api_key_raises() -> None:
    provider = GeminiInteractionsProvider()
    with pytest.raises(APIError) as exc_info:
        await provider.build_request(
            client=_BaseFakeClient(),
            config=_make_gemini_interactions_config(api_key=""),
        )
    assert exc_info.value.error_type == "missing_api_key"


@pytest.mark.asyncio
async def test_gemini_interactions_parse_response_failed_status() -> None:
    provider = GeminiInteractionsProvider()
    with pytest.raises(APIError) as exc_info:
        await provider.parse_response(
            client=_BaseFakeClient(),
            response_data={"status": "failed", "faults": [{"message": "blocked"}]},
            session=None,
        )
    assert exc_info.value.error_type == "failed"
    assert "blocked" in str(exc_info.value)


@pytest.mark.asyncio
async def test_gemini_interactions_lite_model_never_gets_grounding() -> None:
    provider = GeminiInteractionsProvider()
    config = _make_gemini_interactions_config(
        enable_grounding=True,
        provider_settings={"model": "gemini-3.1-flash-lite-image"},
    )
    request = await provider.build_request(client=_BaseFakeClient(), config=config)
    assert "tools" not in request.payload


@pytest.mark.asyncio
async def test_google_nano_banana_3_request_size_and_background() -> None:
    request = await GoogleProvider().build_request(
        client=_BaseFakeClient(),
        config=_make_google_config(
            resolution="2K",
            provider_settings={"background": "transparent"},
        ),
    )
    image_config = request.payload["generationConfig"]["imageConfig"]
    assert image_config["imageSize"] == "2K"
    assert image_config["background"] == "transparent"


@pytest.mark.asyncio
async def test_google_nano_banana_3_normalizes_lowercase_8k() -> None:
    request = await GoogleProvider().build_request(
        client=_BaseFakeClient(),
        config=_make_google_config(resolution="8k"),
    )
    assert request.payload["generationConfig"]["imageConfig"]["imageSize"] == "8K"


@pytest.mark.parametrize(
    "provider_settings", [None, {}, {"background": ""}, {"background": "AUTO"}]
)
@pytest.mark.asyncio
async def test_google_nano_banana_3_omits_default_background(
    provider_settings: dict[str, Any] | None,
) -> None:
    request = await GoogleProvider().build_request(
        client=_BaseFakeClient(),
        config=_make_google_config(provider_settings=provider_settings),
    )
    image_config = request.payload["generationConfig"]["imageConfig"]
    assert "background" not in image_config


@pytest.mark.parametrize(
    ("model", "expected_resolution"),
    [
        ("gemini-3-pro-image", "4K"),
        ("gemini-3.1-flash-lite-image", "1K"),
    ],
)
@pytest.mark.asyncio
async def test_google_non_nb3_8k_is_downgraded(
    model: str, expected_resolution: str
) -> None:
    with patch("tl.api.google.logger.warning") as warning:
        request = await GoogleProvider().build_request(
            client=_BaseFakeClient(),
            config=_make_google_config(model=model, resolution="8K"),
        )
    assert request.payload["generationConfig"]["imageConfig"]["imageSize"] == (
        expected_resolution
    )
    warning.assert_called_once()
    assert "不支持 8K" in str(warning.call_args)


@pytest.mark.asyncio
async def test_google_non_nb3_background_is_ignored() -> None:
    with patch("tl.api.google.logger.warning") as warning:
        request = await GoogleProvider().build_request(
            client=_BaseFakeClient(),
            config=_make_google_config(
                model="gemini-3-pro-image",
                provider_settings={"background": "transparent"},
            ),
        )
    image_config = request.payload["generationConfig"]["imageConfig"]
    assert "background" not in image_config
    warning.assert_called_once()
    assert "background" in str(warning.call_args)


@pytest.mark.asyncio
async def test_google_custom_resolution_remains_case_sensitive_passthrough() -> None:
    request = await GoogleProvider().build_request(
        client=_BaseFakeClient(),
        config=_make_google_config(resolution="custom-size"),
    )
    assert request.payload["generationConfig"]["imageConfig"]["imageSize"] == (
        "custom-size"
    )


@pytest.mark.asyncio
async def test_google_nano_banana_3_supports_grounding() -> None:
    request = await GoogleProvider().build_request(
        client=_BaseFakeClient(),
        config=_make_google_config(enable_grounding=True),
    )
    assert request.payload["tools"] == [{"googleSearch": {}}]


@pytest.mark.asyncio
async def test_gemini_interactions_nano_banana_3_request_features() -> None:
    model = "gemini-nano-banana-3"
    request = await GeminiInteractionsProvider().build_request(
        client=_BaseFakeClient(),
        config=_make_gemini_interactions_config(
            model=model,
            resolution="8K",
            aspect_ratio="1:4",
            enable_grounding=True,
            provider_settings={
                "model": model,
                "image_search": True,
                "thinking_level": "medium",
                "background": "transparent",
            },
        ),
    )
    assert request.payload["tools"] == [
        {"type": "google_search", "search_types": ["web_search", "image_search"]}
    ]
    assert request.payload["generation_config"]["thinking_level"] == "medium"
    assert request.payload["response_format"]["image_size"] == "8K"
    assert request.payload["response_format"]["aspect_ratio"] == "1:4"
    assert request.payload["response_format"]["background"] == "transparent"


@pytest.mark.asyncio
async def test_gemini_interactions_nano_banana_3_text_image_background() -> None:
    model = "gemini-nano-banana-3"
    request = await GeminiInteractionsProvider().build_request(
        client=_BaseFakeClient(),
        config=_make_gemini_interactions_config(
            model=model,
            response_modalities="TEXT_IMAGE",
            provider_settings={"model": model, "background": "transparent"},
        ),
    )
    response_format = request.payload["response_format"]
    assert isinstance(response_format, list)
    assert response_format[1]["background"] == "transparent"


@pytest.mark.asyncio
async def test_gemini_interactions_nano_banana_21_gates_8k_but_keeps_features() -> None:
    model = "gemini-nano-banana-2.1"
    with patch("tl.api.gemini_interactions.logger.warning") as warning:
        request = await GeminiInteractionsProvider().build_request(
            client=_BaseFakeClient(),
            config=_make_gemini_interactions_config(
                model=model,
                resolution="8K",
                aspect_ratio="8:1",
                enable_grounding=True,
                provider_settings={
                    "model": model,
                    "image_search": True,
                    "thinking_level": "high",
                },
            ),
        )
    assert request.payload["response_format"]["image_size"] == "4K"
    assert request.payload["response_format"]["aspect_ratio"] == "8:1"
    assert request.payload["generation_config"]["thinking_level"] == "high"
    assert request.payload["tools"] == [
        {"type": "google_search", "search_types": ["web_search", "image_search"]}
    ]
    warning.assert_called_once()
    assert "已降级为 4K" in str(warning.call_args)


@pytest.mark.parametrize(
    ("model", "background"),
    [
        ("gemini-nano-banana-3", None),
        ("gemini-nano-banana-3", ""),
        ("gemini-nano-banana-3", "auto"),
        ("gemini-3-pro-image", "transparent"),
    ],
)
@pytest.mark.asyncio
async def test_gemini_interactions_background_default_or_unsupported_is_omitted(
    model: str, background: str | None
) -> None:
    settings: dict[str, Any] = {"model": model}
    if background is not None:
        settings["background"] = background
    with patch("tl.api.gemini_interactions.logger.warning") as warning:
        request = await GeminiInteractionsProvider().build_request(
            client=_BaseFakeClient(),
            config=_make_gemini_interactions_config(
                model=model,
                provider_settings=settings,
            ),
        )
    assert "background" not in request.payload["response_format"]
    if model == "gemini-3-pro-image" and background == "transparent":
        warning.assert_called_once()
    else:
        warning.assert_not_called()


@pytest.mark.parametrize(
    ("thinking_level", "expected"), [("medium", None), ("high", "high")]
)
@pytest.mark.asyncio
async def test_gemini_interactions_flash31_keeps_old_parameter_gates(
    thinking_level: str, expected: str | None
) -> None:
    model = "gemini-3.1-flash-image"
    with patch("tl.api.gemini_interactions.logger.warning") as warning:
        request = await GeminiInteractionsProvider().build_request(
            client=_BaseFakeClient(),
            config=_make_gemini_interactions_config(
                model=model,
                aspect_ratio="1:4",
                enable_grounding=True,
                provider_settings={
                    "model": model,
                    "image_search": True,
                    "thinking_level": thinking_level,
                },
            ),
        )
    generation_config = request.payload["generation_config"]
    if expected is None:
        assert "thinking_level" not in generation_config
        warning.assert_called_once()
    else:
        assert generation_config["thinking_level"] == expected
        warning.assert_not_called()
    assert request.payload["response_format"]["aspect_ratio"] == "1:4"
    assert request.payload["tools"] == [
        {"type": "google_search", "search_types": ["web_search", "image_search"]}
    ]


@pytest.mark.asyncio
async def test_gemini_interactions_pro_keeps_extreme_ratio_gate() -> None:
    model = "gemini-3-pro-image"
    with patch("tl.api.gemini_interactions.logger.warning") as warning:
        request = await GeminiInteractionsProvider().build_request(
            client=_BaseFakeClient(),
            config=_make_gemini_interactions_config(
                model=model,
                aspect_ratio="1:4",
                provider_settings={"model": model},
            ),
        )
    assert "aspect_ratio" not in request.payload["response_format"]
    warning.assert_called_once()
    assert "极端比例" in str(warning.call_args)


@pytest.mark.asyncio
async def test_candidate_with_overrides_reaches_both_gemini_request_bodies() -> None:
    from tl.provider_settings import candidate_with_overrides
    from tl.tl_api import GeminiAPIClient

    candidate = ProviderCandidate(
        id="google#nb3",
        api_type="google",
        settings={
            "api_keys": ["key"],
            "model": "gemini-nano-banana-3",
            "resolution": "1K",
            "aspect_ratio": "1:1",
        },
    )
    overridden = candidate_with_overrides(
        candidate,
        {"resolution": "8K", "background": "transparent"},
    )
    base_config = ApiRequestConfig(
        model="",
        prompt="draw a cat",
        api_type="google",
        api_key="test-key",
    )
    resolution, aspect_ratio = GeminiAPIClient._candidate_resolution_values(
        base_config, overridden
    )
    assert resolution == "8K"
    assert aspect_ratio == "1:1"

    google_request = await GoogleProvider().build_request(
        client=_BaseFakeClient(),
        config=_make_google_config(
            model=overridden.model,
            resolution=resolution,
            aspect_ratio=aspect_ratio,
            provider_settings=overridden.settings,
        ),
    )
    google_image_config = google_request.payload["generationConfig"]["imageConfig"]
    assert google_image_config["imageSize"] == "8K"
    assert google_image_config["background"] == "transparent"

    interactions_model = overridden.model
    interactions_request = await GeminiInteractionsProvider().build_request(
        client=_BaseFakeClient(),
        config=_make_gemini_interactions_config(
            model=interactions_model,
            resolution=resolution,
            aspect_ratio=aspect_ratio,
            provider_settings={
                **overridden.settings,
                "model": interactions_model,
            },
        ),
    )
    interactions_format = interactions_request.payload["response_format"]
    assert interactions_format["image_size"] == "8K"
    assert interactions_format["background"] == "transparent"


def _make_minimax_config(**overrides: Any) -> ApiRequestConfig:
    kwargs: dict[str, Any] = {
        "model": "",
        "prompt": "draw a cat",
        "api_type": "minimax",
        "api_key": "test-key",
        "resolution": "1K",
        "aspect_ratio": "1:1",
        "provider_settings": {"model": "image-01"},
    }
    kwargs.update(overrides)
    return ApiRequestConfig(**kwargs)


@pytest.mark.asyncio
async def test_minimax_prompt_over_1500_raises_non_retryable() -> None:
    provider = MiniMaxProvider()
    config = _make_minimax_config(prompt="x" * 1501)
    with pytest.raises(Exception) as exc_info:
        await provider.build_request(client=_BaseFakeClient(), config=config)
    assert getattr(exc_info.value, "retryable", True) is False


@pytest.mark.asyncio
async def test_minimax_subject_reference_truncated_to_one() -> None:
    provider = MiniMaxProvider()
    config = _make_minimax_config(
        reference_images=[f"https://example.com/{i}.png" for i in range(11)]
    )
    references = await provider._build_subject_reference(
        client=_BaseFakeClient(), config=config, settings={}
    )
    assert len(references) == 1
    assert references[0]["type"] == "character"


@pytest.mark.asyncio
async def test_minimax_parse_response_reports_safety_block_count() -> None:
    provider = MiniMaxProvider()
    with pytest.raises(Exception) as exc_info:
        await provider.parse_response(
            client=_BaseFakeClient(),
            response_data={
                "data": {},
                "metadata": {"success_count": 0, "failed_count": 2},
                "base_resp": {"status_code": 0, "status_msg": "success"},
            },
            session=None,
        )
    assert "内容安全" in str(exc_info.value)


def _make_senseaudio_config(**kwargs: Any) -> ApiRequestConfig:
    data: dict[str, Any] = {
        "model": SENSEAUDIO_DEFAULT_MODEL,
        "prompt": "画一只猫",
        "api_type": "senseaudio",
        "api_key": "test-key",
        "resolution": "1K",
        "aspect_ratio": "1:1",
    }
    data.update(kwargs)
    return ApiRequestConfig(**data)


def _senseaudio_client(proxy: Any = None) -> SimpleNamespace:
    return SimpleNamespace(
        _request_has_proxy=lambda config: bool(proxy),
        _request_http_proxy=lambda config: proxy,
        _download_image=AsyncMock(return_value=(None, "/tmp/result.png")),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"model": "unsupported"}, "invalid_model"),
        ({"api_key": None}, "missing_api_key"),
        ({"prompt": " "}, "empty_prompt"),
        ({"prompt": "猫" * 6001}, "prompt_too_long"),
        ({"model": "sensenova-u1-fast", "prompt": "猫" * 2001}, "prompt_too_long"),
        ({"provider_settings": {"size": "2048x2048"}}, "invalid_size"),
        ({"provider_settings": {"request_mode": "other"}}, "invalid_request"),
        ({"provider_settings": {"seed": "1.5"}}, "invalid_request"),
        ({"reference_images": [""]}, "invalid_reference_image"),
    ],
)
async def test_senseaudio_invalid_input_is_not_retryable(
    overrides: dict[str, Any], error: str
) -> None:
    with pytest.raises(APIError) as exc:
        await SenseAudioProvider().build_request(
            client=_senseaudio_client(), config=_make_senseaudio_config(**overrides)
        )
    assert exc.value.error_type == error
    assert exc.value.retryable is False


@pytest.mark.asyncio
async def test_senseaudio_candidate_and_request_contract() -> None:
    from tl.api.registry import get_api_provider
    from tl.plugin_config import ConfigLoader

    settings = {
        "__template_key": "senseaudio",
        "model": SENSEAUDIO_DEFAULT_MODEL,
        "api_keys": ["test-key"],
        "size": "",
        "request_mode": "sync",
    }
    cfg = ConfigLoader(
        {
            "provider_settings": {
                "provider_polling": ["senseaudio"],
                "provider_overrides": [settings],
            }
        }
    ).load()
    assert not cfg.provider_config_errors
    candidate = cfg.provider_candidates[0]
    assert candidate.api_type == "senseaudio"
    assert candidate.supports_image_edit
    assert candidate_reference_limit(candidate) == 1
    candidate.settings["max_reference_images"] = 99
    assert candidate_reference_limit(candidate) == 1

    request = await get_api_provider("senseaudio").build_request(
        client=_senseaudio_client(),
        config=_make_senseaudio_config(
            model=candidate.model, provider_settings=candidate.settings
        ),
    )
    assert request.payload["size"] == "1024x1024"
    assert "seed" not in request.payload
    cap = candidate_capability(candidate)
    assert cap["native_batch_limit"] == 1
    assert cap["parameters"]["resolution"]["enum"] == ["1K", "2K"]
    assert generation_fields(candidate)["max_reference_images"]["maximum"] == 1
    candidate.settings["model"] = "senseaudio-image-1.0-260319"
    assert generation_fields(candidate)["resolution"]["enum"] == ["1K"]
    candidate.settings["size"] = "1328x1328"
    assert "resolution" not in generation_fields(candidate)


@pytest.mark.asyncio
async def test_sensenova_u15_size_4k_preserves_aspect_ratio() -> None:
    """4K 非方形请求单边触顶后按比例重算另一边，比例不得失真。"""
    assert _resolve_u15_size(resolution="4K", aspect_ratio="16:9") == "4096x2304"
    assert _resolve_u15_size(resolution="4K", aspect_ratio="9:16") == "2304x4096"
    assert _resolve_u15_size(resolution="4K", aspect_ratio="4:3") == "4096x3072"
    assert _resolve_u15_size(resolution="4K", aspect_ratio="3:4") == "3072x4096"
    assert _resolve_u15_size(resolution="4K", aspect_ratio="1:1") == "4096x4096"
    for ratio, expected in (("3:1", 3.0), ("1:3", 1 / 3)):
        size = _resolve_u15_size(resolution="4K", aspect_ratio=ratio)
        width, height = (int(part) for part in size.split("x"))
        assert width % 32 == 0 and height % 32 == 0
        assert 512 <= width <= 4096 and 512 <= height <= 4096
        assert abs(width / height - expected) < 0.05
