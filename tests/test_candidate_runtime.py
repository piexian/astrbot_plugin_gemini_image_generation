from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date

import pytest

from tl.api_types import APIError, ApiRequestConfig
from tl.key_manager import KeyManager
from tl.tl_api import GeminiAPIClient


@dataclass
class _Candidate:
    id: str
    api_type: str
    model: str
    settings: dict
    api_base: str = ""
    model_alias: str | None = None

    @property
    def api_keys(self) -> list[str]:
        return self.settings.get("api_keys") or []

    @property
    def proxy(self) -> str | None:
        return self.settings.get("proxy")


@dataclass
class _Config:
    provider_overrides: dict[str, dict]


@pytest.mark.asyncio
async def test_key_manager_shares_daily_usage_for_same_key_across_candidates() -> None:
    manager = KeyManager(
        _Config(
            provider_overrides={
                "google#1": {"api_keys": ["same-key"], "daily_limit_per_key": 1},
                "google#2": {"api_keys": ["same-key"], "daily_limit_per_key": 1},
            }
        )
    )

    first_key = await manager.get_available_key("google#1")
    second_key = await manager.get_available_key("google#2")

    assert first_key == "same-key"
    assert second_key is None


@pytest.mark.asyncio
async def test_key_manager_keeps_same_key_separate_across_provider_types() -> None:
    manager = KeyManager(
        _Config(
            provider_overrides={
                "google#1": {"api_keys": ["same-key"], "daily_limit_per_key": 1},
                "openai#1": {"api_keys": ["same-key"], "daily_limit_per_key": 1},
            }
        )
    )

    first_key = await manager.get_available_key("google#1")
    second_key = await manager.get_available_key("openai#1")

    assert first_key == "same-key"
    assert second_key == "same-key"


@pytest.mark.asyncio
async def test_key_manager_ignores_malformed_persisted_usage_count() -> None:
    today = date.today().isoformat()

    async def get_kv(key, default):
        return {
            "google#1": {
                "keys": {
                    "bad-key": {
                        "usage_count": "not-a-number",
                        "last_reset_date": today,
                    },
                    "good-key": {
                        "usage_count": "3",
                        "last_reset_date": today,
                    },
                }
            }
        }

    manager = KeyManager(
        _Config(
            provider_overrides={
                "google#1": {
                    "api_keys": ["bad-key", "good-key"],
                    "daily_limit_per_key": 10,
                },
            }
        ),
        get_kv=get_kv,
    )

    await manager._load_from_kv()
    status = manager.get_key_status("google#1")

    assert status["keys"][0]["usage_today"] == 0
    assert status["keys"][1]["usage_today"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", ["cancelled", "timeout"])
async def test_candidate_polling_stops_on_framework_timeout_errors(
    error_type: str,
) -> None:
    client = GeminiAPIClient(["fallback"])
    first = _Candidate(
        id="google#1",
        api_type="google",
        model="gemini-3-pro-image-preview",
        settings={"api_keys": ["candidate-key"]},
    )
    second = _Candidate(
        id="openai#1",
        api_type="openai",
        model="gpt-image",
        settings={"api_keys": ["candidate-key"]},
    )
    client.set_provider_candidates([first, second])
    original_config = ApiRequestConfig(model="", prompt="test", api_type="")
    attempted: list[str] = []

    async def fake_generate_image_single(**kwargs):
        attempted.append(kwargs["config"].candidate_id)
        raise APIError("stop", None, error_type)

    client._generate_image_single = fake_generate_image_single  # type: ignore[method-assign]

    with pytest.raises(APIError, match="stop") as exc_info:
        await client._generate_image_with_candidates(original_config)

    assert exc_info.value.error_type == error_type
    assert attempted == ["google#1"]


@pytest.mark.asyncio
async def test_candidate_polling_shares_total_timeout_across_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = GeminiAPIClient(["fallback"])
    first = _Candidate(
        id="google#1",
        api_type="google",
        model="gemini-3-pro-image-preview",
        settings={"api_keys": ["candidate-key"]},
    )
    second = _Candidate(
        id="google#2",
        api_type="google",
        model="gemini-3-pro-image-preview",
        settings={"api_keys": ["candidate-key"]},
    )
    client.set_provider_candidates([first, second])
    original_config = ApiRequestConfig(model="", prompt="test", api_type="")
    attempted: list[tuple[str, int | None]] = []

    class _FakeLoop:
        def __init__(self) -> None:
            self.times = iter([100.0, 100.0, 107.0])

        def time(self) -> float:
            return next(self.times, 107.0)

    async def fake_generate_image_single(**kwargs):
        attempted.append((kwargs["config"].candidate_id, kwargs.get("max_total_time")))
        raise APIError("fail", 500, "server_error")

    monkeypatch.setattr("tl.tl_api.asyncio.get_running_loop", lambda: _FakeLoop())
    client._generate_image_single = fake_generate_image_single  # type: ignore[method-assign]

    with pytest.raises(APIError, match="fail"):
        await client._generate_image_with_candidates(
            original_config,
            max_total_time=10,
        )

    assert attempted == [("google#1", 10), ("google#2", 3)]


@pytest.mark.asyncio
async def test_http_failure_retry_timeout_falls_back_to_next_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = GeminiAPIClient(["fallback"])
    first = _Candidate(
        id="openai_images#1",
        api_type="openai_images",
        model="gpt-image-1",
        settings={"api_keys": ["candidate-key"]},
    )
    second = _Candidate(
        id="google#1",
        api_type="google",
        model="gemini-image",
        settings={"api_keys": ["candidate-key"]},
    )
    client.set_provider_candidates([first, second])
    original_config = ApiRequestConfig(model="", prompt="test", api_type="")
    attempted: list[tuple[str, int | None]] = []
    responses: list[object] = [
        APIError("上游 504 timeout", 504, "timeout", retryable=None),
        asyncio.TimeoutError("socket read timeout"),
    ]
    perform_calls = 0

    async def get_session(_proxy):
        return object()

    async def perform(*_args, **_kwargs):
        nonlocal perform_calls
        perform_calls += 1
        response = responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(client, "_get_session", get_session)
    monkeypatch.setattr(client, "_perform_request", perform)
    monkeypatch.setattr("tl.tl_api.asyncio.sleep", no_sleep)

    async def fake_generate_image_single(**kwargs):
        candidate_id = kwargs["config"].candidate_id
        attempted.append((candidate_id, kwargs.get("max_total_time")))
        if candidate_id == first.id:
            return await client._make_request(
                "https://provider.test/v1",
                {},
                {},
                "openai_images",
                "gpt-image-1",
                max_retries=2,
                total_timeout=1,
                max_total_time=kwargs["max_total_time"],
                config=kwargs["config"],
            )
        return (["fallback-image"], [], None, None)

    client._generate_image_single = fake_generate_image_single  # type: ignore[method-assign]

    result = await client._generate_image_with_candidates(
        original_config,
        max_retries=2,
        total_timeout=1,
        max_total_time=10,
    )

    assert result[0] == ["fallback-image"]
    assert [candidate_id for candidate_id, _ in attempted] == [first.id, second.id]
    assert all(remaining is not None and remaining > 0 for _, remaining in attempted)
    assert perform_calls == 2


@pytest.mark.asyncio
async def test_first_transport_timeout_still_stops_candidate_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = GeminiAPIClient(["fallback"])
    first = _Candidate(
        id="openai_images#1",
        api_type="openai_images",
        model="gpt-image-1",
        settings={"api_keys": ["candidate-key"]},
    )
    second = _Candidate(
        id="google#1",
        api_type="google",
        model="gemini-image",
        settings={"api_keys": ["candidate-key"]},
    )
    client.set_provider_candidates([first, second])
    original_config = ApiRequestConfig(model="", prompt="test", api_type="")
    attempted: list[str] = []
    perform_calls = 0

    async def get_session(_proxy):
        return object()

    async def perform(*_args, **_kwargs):
        nonlocal perform_calls
        perform_calls += 1
        raise asyncio.TimeoutError("socket read timeout")

    monkeypatch.setattr(client, "_get_session", get_session)
    monkeypatch.setattr(client, "_perform_request", perform)

    async def fake_generate_image_single(**kwargs):
        attempted.append(kwargs["config"].candidate_id)
        if kwargs["config"].candidate_id == first.id:
            return await client._make_request(
                "https://provider.test/v1",
                {},
                {},
                "openai_images",
                "gpt-image-1",
                max_retries=3,
                total_timeout=1,
                max_total_time=10,
                config=kwargs["config"],
            )
        return (["must-not-be-used"], [], None, None)

    client._generate_image_single = fake_generate_image_single  # type: ignore[method-assign]

    with pytest.raises(APIError) as exc_info:
        await client._generate_image_with_candidates(
            original_config,
            max_retries=3,
            total_timeout=1,
            max_total_time=10,
        )

    assert exc_info.value.error_type == "outcome_unknown"
    assert attempted == [first.id]
    assert perform_calls == 1


@pytest.mark.asyncio
async def test_framework_cancellation_still_stops_candidate_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = GeminiAPIClient(["fallback"])
    first = _Candidate(
        id="openai_images#1",
        api_type="openai_images",
        model="gpt-image-1",
        settings={"api_keys": ["candidate-key"]},
    )
    second = _Candidate(
        id="google#1",
        api_type="google",
        model="gemini-image",
        settings={"api_keys": ["candidate-key"]},
    )
    client.set_provider_candidates([first, second])
    original_config = ApiRequestConfig(model="", prompt="test", api_type="")
    attempted: list[str] = []

    async def get_session(_proxy):
        return object()

    async def perform(*_args, **_kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(client, "_get_session", get_session)
    monkeypatch.setattr(client, "_perform_request", perform)

    async def fake_generate_image_single(**kwargs):
        attempted.append(kwargs["config"].candidate_id)
        if kwargs["config"].candidate_id == first.id:
            return await client._make_request(
                "https://provider.test/v1",
                {},
                {},
                "openai_images",
                "gpt-image-1",
                max_retries=3,
                total_timeout=1,
                max_total_time=10,
                config=kwargs["config"],
            )
        return (["must-not-be-used"], [], None, None)

    client._generate_image_single = fake_generate_image_single  # type: ignore[method-assign]

    with pytest.raises(APIError) as exc_info:
        await client._generate_image_with_candidates(
            original_config,
            max_retries=3,
            total_timeout=1,
            max_total_time=10,
        )

    assert exc_info.value.error_type == "cancelled"
    assert attempted == [first.id]
