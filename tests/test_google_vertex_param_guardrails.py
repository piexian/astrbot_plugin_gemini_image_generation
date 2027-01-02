from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import urlparse

import pytest

from tl.api.gemini_interactions import GeminiInteractionsProvider
from tl.api.google import GoogleProvider
from tl.api.vertex import VertexProvider
from tl.api_types import ApiRequestConfig
from tl.plugin_config import ConfigLoader, ProviderCandidate
from tl.provider_capabilities import (
    candidate_reference_limit,
    google_reference_cap,
    select_candidates,
)

_PNG_BASE64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="


class _PayloadClient:
    async def _process_reference_image(
        self, image_input: str, idx: int, mode: str
    ) -> tuple[str, str, bool]:
        return "image/png", _PNG_BASE64, False

    def _validate_b64_with_fallback(
        self, data: str, context: str = ""
    ) -> tuple[str, bool]:
        return data, True

    def _ensure_mime_type(self, mime: str | None) -> str:
        return mime or "image/png"


def _config(
    model: str,
    api_type: str,
    *,
    provider_settings: dict[str, Any] | None = None,
    reference_images: list[str] | None = None,
    api_base: str | None = None,
    temperature: float = 0.7,
    seed: int | None = None,
) -> ApiRequestConfig:
    settings = {"model": model}
    settings.update(provider_settings or {})
    return ApiRequestConfig(
        model=model,
        prompt="draw a cat",
        api_type=api_type,
        api_base=api_base,
        api_key="k",
        resolution="1K",
        response_modalities="IMAGE",
        reference_images=reference_images,
        provider_settings=settings,
        temperature=temperature,
        seed=seed,
    )


def _warning_texts(logger: Any) -> list[str]:
    return [str(call) for call in logger.warning.call_args_list]


def _candidate(
    api_type: str, model: str, *, max_reference_images: int = 6
) -> ProviderCandidate:
    return ProviderCandidate(
        id=f"{api_type}#1",
        api_type=api_type,
        settings={
            "model": model,
            "api_keys": ["k"],
            "max_reference_images": max_reference_images,
        },
        supports_image_edit=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("api_type", ["google", "vertex"])
@pytest.mark.parametrize(
    ("model", "temperature", "seed", "expect_warning", "expect_sampling"),
    [
        ("gemini-nano-banana-3", 0.7, None, False, False),
        ("gemini-nano-banana-2.1", 0.7, None, False, False),
        ("gemini-nano-banana-3", 1.2, None, True, False),
        ("gemini-nano-banana-2.1", 0.7, 123, True, False),
        ("gemini-3-pro-image", 0.7, 7, False, True),
        ("gemini-3.1-flash-image", 0.7, 7, False, True),
    ],
)
async def test_google_and_vertex_temperature_seed_guardrails(
    api_type: str,
    model: str,
    temperature: float,
    seed: int | None,
    expect_warning: bool,
    expect_sampling: bool,
) -> None:
    provider = GoogleProvider() if api_type == "google" else VertexProvider()
    config = _config(
        model,
        api_type,
        temperature=temperature,
        seed=seed,
    )

    with (
        patch("tl.api.google.logger") as google_logger,
        patch("tl.api.vertex.logger") as vertex_logger,
    ):
        request = await provider.build_request(client=_PayloadClient(), config=config)

    generation_config = request.payload["generationConfig"]
    if expect_sampling:
        assert generation_config["temperature"] == temperature
        assert generation_config["seed"] == seed
    else:
        assert "temperature" not in generation_config
        assert "seed" not in generation_config

    warnings = _warning_texts(google_logger) + _warning_texts(vertex_logger)
    sampling_warnings = [
        warning for warning in warnings if "temperature/seed" in warning
    ]
    if expect_warning:
        assert len(sampling_warnings) == 1
    else:
        assert not sampling_warnings


@pytest.mark.asyncio
@pytest.mark.parametrize("api_type", ["google", "vertex"])
@pytest.mark.parametrize(
    ("model", "level", "expected", "expect_warning"),
    [
        ("gemini-nano-banana-3", "minimal", "MINIMAL", False),
        ("gemini-nano-banana-3", "medium", "MEDIUM", False),
        ("gemini-nano-banana-3", "high", "HIGH", False),
        ("gemini-nano-banana-2.1", "minimal", "MINIMAL", False),
        ("gemini-nano-banana-2.1", "medium", "MEDIUM", False),
        ("gemini-nano-banana-2.1", "high", "HIGH", False),
        ("gemini-3.1-flash-image", "minimal", "MINIMAL", False),
        ("gemini-3.1-flash-image", "high", "HIGH", False),
        ("gemini-3.1-flash-image", "medium", None, True),
        ("gemini-3.1-flash-lite-image", "minimal", "MINIMAL", False),
        ("gemini-3.1-flash-lite-image", "high", "HIGH", False),
        ("gemini-3.1-flash-lite-image", "medium", None, True),
        ("gemini-3-pro-image", "high", None, True),
        ("gemini-3-pro-image", "minimal", None, True),
        ("gemini-2.5-flash-image", "high", None, True),
        ("custom-model-x", "minimal", None, True),
        ("gemini-nano-banana-3", "", None, False),
    ],
)
async def test_google_and_vertex_thinking_level_payload_matrix(
    api_type: str,
    model: str,
    level: str,
    expected: str | None,
    expect_warning: bool,
) -> None:
    provider = GoogleProvider() if api_type == "google" else VertexProvider()
    config = _config(
        model,
        api_type,
        provider_settings={"thinking_level": level},
    )

    with (
        patch("tl.api.google.logger") as google_logger,
        patch("tl.api.vertex.logger") as vertex_logger,
    ):
        request = await provider.build_request(client=_PayloadClient(), config=config)

    generation_config = request.payload["generationConfig"]
    if expected is None:
        assert "thinkingConfig" not in generation_config
    else:
        assert generation_config["thinkingConfig"] == {"thinkingLevel": expected}

    warnings = _warning_texts(google_logger) + _warning_texts(vertex_logger)
    thinking_warnings = [warning for warning in warnings if "thinking_level" in warning]
    if expect_warning:
        assert len(thinking_warnings) == 1
        assert model in thinking_warnings[0]
        assert level in thinking_warnings[0]
    else:
        assert not thinking_warnings


@pytest.mark.parametrize("model", ["gemini-nano-banana-3", "gemini-nano-banana-2.1"])
def test_gemini_interactions_skips_sampling_parameters_for_nano_banana(
    model: str,
) -> None:
    provider = GeminiInteractionsProvider()
    config = _config(
        model,
        "gemini_interactions",
        temperature=0.7,
        seed=None,
    )

    with patch("tl.api.gemini_interactions.logger") as logger:
        generation_config = provider._build_generation_config(model, config)

    assert "temperature" not in generation_config
    assert "seed" not in generation_config
    assert not [
        warning for warning in _warning_texts(logger) if "temperature/seed" in warning
    ]


def test_gemini_interactions_keeps_sampling_parameters_for_other_models() -> None:
    provider = GeminiInteractionsProvider()
    config = _config(
        "gemini-3-pro-image",
        "gemini_interactions",
        temperature=0.7,
        seed=7,
    )

    with patch("tl.api.gemini_interactions.logger") as logger:
        generation_config = provider._build_generation_config(
            "gemini-3-pro-image", config
        )

    assert generation_config["temperature"] == 0.7
    assert generation_config["seed"] == 7
    assert not [
        warning for warning in _warning_texts(logger) if "temperature/seed" in warning
    ]


@pytest.mark.asyncio
async def test_config_loader_keeps_handwritten_vertex_thinking_level() -> None:
    config = ConfigLoader(
        {
            "provider_settings": {
                "provider_overrides": [
                    {
                        "__template_key": "vertex",
                        "thinking_level": "medium",
                        "model": "gemini-nano-banana-3",
                        "api_keys": ["k"],
                    }
                ]
            }
        }
    ).load()
    candidate = config.provider_candidates[0]

    assert candidate.settings["thinking_level"] == "medium"
    request_config = _config(
        candidate.model,
        "vertex",
        provider_settings=candidate.settings,
    )
    with (
        patch("tl.api.google.logger"),
        patch("tl.api.vertex.logger"),
    ):
        request = await VertexProvider().build_request(
            client=_PayloadClient(), config=request_config
        )

    assert request.payload["generationConfig"]["thinkingConfig"] == {
        "thinkingLevel": "MEDIUM"
    }


def test_thinking_level_route_filter_matches_declared_capabilities() -> None:
    candidates = [
        _candidate("google", model)
        for model in (
            "gemini-nano-banana-3",
            "gemini-nano-banana-2.1",
            "gemini-3.1-flash-image",
            "gemini-3.1-flash-lite-image",
            "gemini-3-pro-image",
            "gemini-2.5-flash-image",
            "custom-model-x",
        )
    ]

    any_level = select_candidates(
        candidates,
        required_parameters={"thinking_level"},
    )
    assert [candidate.model for candidate in any_level] == [
        "gemini-nano-banana-3",
        "gemini-nano-banana-2.1",
        "gemini-3.1-flash-image",
        "gemini-3.1-flash-lite-image",
    ]

    medium = select_candidates(
        candidates,
        required_parameters={"thinking_level"},
        request_values={"thinking_level": "medium"},
    )
    assert [candidate.model for candidate in medium] == [
        "gemini-nano-banana-3",
        "gemini-nano-banana-2.1",
    ]


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("gemini-2.5-flash-image", 3),
        ("gemini-nano-banana-3", 14),
        ("gemini-3-pro-image", 14),
        ("custom-model-x", 14),
    ],
)
def test_google_reference_cap(model: str, expected: int) -> None:
    assert google_reference_cap(model) == expected


@pytest.mark.parametrize("api_type", ["google", "vertex"])
def test_google_and_vertex_candidate_reference_limits(api_type: str) -> None:
    assert (
        candidate_reference_limit(
            _candidate(api_type, "gemini-2.5-flash-image", max_reference_images=14)
        )
        == 3
    )
    assert (
        candidate_reference_limit(
            _candidate(api_type, "gemini-2.5-flash-image", max_reference_images=2)
        )
        == 2
    )
    assert (
        candidate_reference_limit(
            _candidate(api_type, "gemini-nano-banana-3", max_reference_images=20)
        )
        == 14
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "reference_count", "expected_count"),
    [
        ("gemini-2.5-flash-image", 6, 3),
        ("gemini-nano-banana-3", 8, 8),
    ],
)
async def test_google_payload_applies_model_reference_cap(
    model: str,
    reference_count: int,
    expected_count: int,
) -> None:
    references = [f"reference-{index}" for index in range(reference_count)]
    request = await GoogleProvider().build_request(
        client=_PayloadClient(),
        config=_config(
            model,
            "google",
            reference_images=references,
        ),
    )

    parts = request.payload["contents"][0]["parts"]
    image_parts = [part for part in parts if "inlineData" in part]
    assert len(image_parts) == expected_count


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "location", "api_base", "expect_warning", "expected_host"),
    [
        (
            "gemini-nano-banana-3",
            "us-central1",
            None,
            False,
            "aiplatform.googleapis.com",
        ),
        ("gemini-nano-banana-3", "global", None, False, "aiplatform.googleapis.com"),
        (
            "gemini-nano-banana-3",
            "us-central1",
            "https://proxy.example.test",
            False,
            "proxy.example.test",
        ),
        (
            "gemini-3-pro-image",
            "us-central1",
            None,
            False,
            "aiplatform.googleapis.com",
        ),
    ],
)
async def test_vertex_location_warning_does_not_change_express_url(
    model: str,
    location: str,
    api_base: str | None,
    expect_warning: bool,
    expected_host: str,
) -> None:
    config = _config(
        model,
        "vertex",
        provider_settings={"location": location},
        api_base=api_base,
    )
    with patch("tl.api.vertex.logger") as logger:
        request = await VertexProvider().build_request(
            client=_PayloadClient(), config=config
        )

    assert urlparse(request.url).netloc == expected_host
    warnings = _warning_texts(logger)
    location_warnings = [warning for warning in warnings if "仅支持 global" in warning]
    if expect_warning:
        assert len(location_warnings) == 1
        assert model in location_warnings[0]
        assert location in location_warnings[0]
    else:
        assert not location_warnings


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("location", "expected_host", "expect_warning"),
    [
        ("us-central1", "us-central1-aiplatform.googleapis.com", True),
        ("global", "aiplatform.googleapis.com", False),
    ],
)
async def test_vertex_location_warning_keeps_full_mode_regional_url(
    location: str,
    expected_host: str,
    expect_warning: bool,
) -> None:
    provider = VertexProvider()
    config = _config(
        "gemini-nano-banana-3",
        "vertex",
        provider_settings={
            "location": location,
            "project_id": "project-1",
            "service_account_json": '{"private_key":"fake"}',
        },
    )

    with (
        patch("tl.api.vertex.logger") as logger,
        patch.object(
            provider,
            "_load_service_account",
            return_value=({"private_key": "fake"}, "project-1"),
        ),
        patch.object(
            provider,
            "_get_access_token",
            new=AsyncMock(return_value="token"),
        ),
    ):
        request = await provider.build_request(client=_PayloadClient(), config=config)

    assert urlparse(request.url).netloc == expected_host
    assert request.headers["Authorization"] == "Bearer token"
    warnings = _warning_texts(logger)
    count = len([warning for warning in warnings if "仅支持 global" in warning])
    assert count == (1 if expect_warning else 0)
