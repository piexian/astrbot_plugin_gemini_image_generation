"""验证上游 Retry-After / RetryInfo.retryDelay 解析、退避等待边界与文案拼装。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import aiohttp
import pytest
from aiohttp.client_reqrep import ConnectionKey

from tl.api_types import APIError, ApiRequestConfig
from tl.core.errors import normalize_retry_after
from tl.tl_api import (
    GeminiAPIClient,
    _can_failover_after_http_failure,
    extract_retry_after,
    parse_google_retry_delay,
    parse_retry_after_header,
)


class _FakeResponse:
    def __init__(
        self,
        status: int,
        body: str = "",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self._body = body
        self.headers = headers or {}

    async def text(self) -> str:
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeSession:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    def post(self, *args, **kwargs):
        return self._response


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


def test_parse_retry_after_header_seconds_and_http_dates():
    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)

    assert parse_retry_after_header({"Retry-After": "30"}, now=now) == 30.0
    assert parse_retry_after_header({"retry-after": " 2.5 "}, now=now) == 2.5
    assert (
        parse_retry_after_header(
            {"Retry-After": "Sun, 13 Dec 2026 12:00:45 GMT"}, now=now
        )
        == 45.0
    )
    assert (
        parse_retry_after_header({"Retry-After": "Sun Dec 13 12:00:20 2026"}, now=now)
        == 20.0
    )
    # 过去时间、零、负数与非法值均忽略。
    assert (
        parse_retry_after_header(
            {"Retry-After": "Sun, 13 Dec 2026 11:59:50 GMT"}, now=now
        )
        is None
    )
    assert parse_retry_after_header({"Retry-After": "0"}, now=now) is None
    assert parse_retry_after_header({"Retry-After": "-5"}, now=now) is None
    assert parse_retry_after_header({"Retry-After": "nan"}, now=now) is None
    assert parse_retry_after_header({"Retry-After": "not-a-date"}, now=now) is None


def test_parse_google_retry_delay_and_header_fallback():
    body = {
        "error": {
            "code": 429,
            "message": "Resource exhausted",
            "status": "RESOURCE_EXHAUSTED",
            "details": [
                {"@type": "type.googleapis.com/google.rpc.QuotaFailure"},
                {
                    "@type": "type.googleapis.com/google.rpc.RetryInfo",
                    "retryDelay": "30.5s",
                },
            ],
        }
    }
    assert parse_google_retry_delay(body) == 30.5
    assert (
        parse_google_retry_delay(
            [
                {
                    "error": {
                        "details": [
                            {
                                "@type": "type.googleapis.com/google.rpc.RetryInfo",
                                "retryDelay": "500ms",
                            }
                        ]
                    }
                }
            ]
        )
        == 0.5
    )
    assert (
        parse_google_retry_delay(
            {
                "error": {
                    "details": [
                        {
                            "@type": "type.googleapis.com/google.rpc.RetryInfo",
                            "retryDelay": {"seconds": 12, "nanos": 500_000_000},
                        }
                    ]
                }
            }
        )
        == 12.5
    )
    # 响应头有效时优先使用响应头，响应头缺失或无效时回退 Google RetryInfo。
    assert extract_retry_after({"Retry-After": "18"}, body) == 18.0
    assert extract_retry_after({"Retry-After": "invalid"}, body) == 30.5
    assert extract_retry_after({}, {"error": {"details": []}}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("api_type", "status", "headers", "body", "expected_retry_after"),
    [
        (
            "google",
            429,
            {"Retry-After": "30"},
            '{"error":{"message":"Too many requests"}}',
            30.0,
        ),
        (
            "google",
            429,
            {},
            '{"error":{"message":"Quota exceeded","details":[{"@type":"type.googleapis.com/google.rpc.RetryInfo","retryDelay":"25s"}]}}',
            25.0,
        ),
        (
            "google",
            503,
            {"retry-after": "12"},
            '{"error":{"message":"Service unavailable"}}',
            12.0,
        ),
        (
            "google",
            429,
            {"Retry-After": "18"},
            "Too Many Requests",
            18.0,
        ),
        (
            "vertex",
            429,
            {},
            '{"error":{"code":429,"status":"RESOURCE_EXHAUSTED","message":"Rate limit","details":[{"@type":"type.googleapis.com/google.rpc.RetryInfo","retryDelay":"22s"}]}}',
            22.0,
        ),
    ],
)
async def test_perform_request_attaches_retry_after(
    api_type: str,
    status: int,
    headers: dict[str, str],
    body: str,
    expected_retry_after: float,
):
    client = GeminiAPIClient(["key-1"])
    session = _FakeSession(_FakeResponse(status, body, headers))

    with pytest.raises(APIError) as exc_info:
        await client._perform_request(
            session,  # type: ignore[arg-type]
            "https://api.example/v1/generate",
            {},
            {},
            api_type,
            "gemini-image",
        )

    assert exc_info.value.status_code == status
    assert exc_info.value.retry_after == expected_retry_after


@pytest.mark.asyncio
async def test_make_request_single_key_uses_max_of_retry_after_and_default_backoff(
    monkeypatch: pytest.MonkeyPatch,
):
    client = GeminiAPIClient(["key-1"])
    monkeypatch.setattr(client, "_get_session", AsyncMock(return_value=object()))
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("tl.tl_api.asyncio.sleep", fake_sleep)
    responses = [
        APIError("rate limited", 429, "quota", retry_after=30.0),
        APIError("brief cooldown", 429, "quota", retry_after=2.0),
        (["https://img.example/ok.png"], [], None, None),
    ]
    perform = AsyncMock(side_effect=responses)
    monkeypatch.setattr(client, "_perform_request", perform)

    result = await client._make_request(
        "https://api.example/v1/generate",
        {},
        {"x-goog-api-key": "key-1"},
        "google",
        "gemini-image",
        max_retries=3,
        max_total_time=120,
        config=ApiRequestConfig(
            model="gemini-image", prompt="cat", api_type="google", api_key="key-1"
        ),
    )

    assert result[0] == ["https://img.example/ok.png"]
    # 首次退避 max(4, 30)=30，第二次退避 max(8, 2)=8。
    assert sleeps == [30.0, 8.0]


@pytest.mark.asyncio
async def test_make_request_aborts_immediately_when_retry_after_exceeds_remaining_budget(
    monkeypatch: pytest.MonkeyPatch,
):
    client = GeminiAPIClient(["key-1"])
    monkeypatch.setattr(client, "_get_session", AsyncMock(return_value=object()))
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    class _FakeLoop:
        def time(self) -> float:
            return 100.0

    monkeypatch.setattr("tl.tl_api.asyncio.get_running_loop", lambda: _FakeLoop())
    monkeypatch.setattr("tl.tl_api.asyncio.sleep", fake_sleep)
    perform = AsyncMock(
        side_effect=APIError("rate limited", 429, "quota", retry_after=30.0)
    )
    monkeypatch.setattr(client, "_perform_request", perform)

    with pytest.raises(APIError) as exc_info:
        await client._make_request(
            "https://api.example/v1/generate",
            {},
            {"x-goog-api-key": "key-1"},
            "google",
            "gemini-image",
            max_retries=3,
            max_total_time=20,
            config=ApiRequestConfig(
                model="gemini-image", prompt="cat", api_type="google", api_key="key-1"
            ),
        )

    assert exc_info.value.status_code == 429
    assert exc_info.value.retry_after == 30.0
    assert perform.await_count == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_make_request_skips_truncated_retry_after_http_failure(
    monkeypatch: pytest.MonkeyPatch,
):
    client = GeminiAPIClient(["key-1"])
    monkeypatch.setattr(client, "_get_session", AsyncMock(return_value=object()))
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    class _FakeLoop:
        def time(self) -> float:
            return 100.0

    monkeypatch.setattr("tl.tl_api.asyncio.get_running_loop", lambda: _FakeLoop())
    monkeypatch.setattr("tl.tl_api.asyncio.sleep", fake_sleep)
    perform = AsyncMock(
        side_effect=APIError("上游 504 timeout", 504, "timeout", retryable=None)
    )
    monkeypatch.setattr(client, "_perform_request", perform)

    config = ApiRequestConfig(
        model="gemini-image",
        prompt="cat",
        api_type="google",
        api_key="key-1",
    )
    with pytest.raises(APIError) as exc_info:
        await client._make_request(
            "https://api.example/v1/generate",
            {},
            {},
            "google",
            "gemini-image",
            max_retries=2,
            total_timeout=10,
            max_total_time=5,
            config=config,
            allow_candidate_failover=True,
        )

    error = exc_info.value
    assert error.error_type == "api_error"
    assert error.status_code == 504
    assert error.retryable is False
    assert "上游 504 timeout" in error.message
    assert "剩余预算不足以完成一次有效重试" in error.message
    assert perform.await_count == 1
    assert sleeps == [4.0]


@pytest.mark.asyncio
async def test_make_request_stops_after_retry_transport_timeout_without_extra_retry(
    monkeypatch: pytest.MonkeyPatch,
):
    client = GeminiAPIClient(["key-1"])
    monkeypatch.setattr(client, "_get_session", AsyncMock(return_value=object()))
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("tl.tl_api.asyncio.sleep", fake_sleep)
    perform = AsyncMock(
        side_effect=[
            APIError("上游 504 timeout", 504, "api_error", retryable=None),
            asyncio.TimeoutError("sock read timeout"),
        ]
    )
    monkeypatch.setattr(client, "_perform_request", perform)

    config = ApiRequestConfig(
        model="gpt-image-1",
        prompt="cat",
        api_type="openai_images",
        api_key="key-1",
    )
    with pytest.raises(APIError) as exc_info:
        await client._make_request(
            "https://api.example/v1/images/generations",
            {},
            {},
            "openai_images",
            "gpt-image-1",
            max_retries=5,
            total_timeout=10,
            max_total_time=60,
            config=config,
        )

    error = exc_info.value
    assert error.error_type == "outcome_unknown"
    assert error.status_code is None
    assert error.retryable is False
    assert perform.await_count == 2
    assert sleeps == [4.0]


@pytest.mark.asyncio
async def test_http_failure_memory_clears_after_ambiguous_transport_timeout(
    monkeypatch: pytest.MonkeyPatch,
):
    client = GeminiAPIClient(["key-1"])
    monkeypatch.setattr(client, "_get_session", AsyncMock(return_value=object()))

    class _FakeLoop:
        def __init__(self) -> None:
            self.times = iter([0.0, 0.0, 0.0, 0.0, 0.0, 6.0])

        def time(self) -> float:
            return next(self.times, 6.0)

    monkeypatch.setattr("tl.tl_api.asyncio.get_running_loop", lambda: _FakeLoop())
    monkeypatch.setattr("tl.tl_api.asyncio.sleep", AsyncMock())
    perform = AsyncMock(
        side_effect=[
            APIError("首次网关 504", 504, "api_error"),
            asyncio.TimeoutError("sock read timeout"),
            (["https://img.example/retried.png"], [], None, None),
        ]
    )
    monkeypatch.setattr(client, "_perform_request", perform)

    result = await client._make_request(
        "https://api.example/v1/generate",
        {},
        {},
        "google",
        "gemini-image",
        max_retries=3,
        total_timeout=10,
        max_total_time=10,
        config=ApiRequestConfig(
            model="gemini-image", prompt="cat", api_type="google", api_key="key-1"
        ),
        allow_candidate_failover=True,
    )

    assert result[0] == ["https://img.example/retried.png"]
    # 第三轮剩余预算已低于重试窗口，但最近一次在途超时清除了旧的 504 记忆。
    assert perform.await_count == 3


@pytest.mark.asyncio
async def test_http_200_provider_error_clears_previous_http_failure_memory(
    monkeypatch: pytest.MonkeyPatch,
):
    client = GeminiAPIClient(["key-1"])
    monkeypatch.setattr(client, "_get_session", AsyncMock(return_value=object()))
    monkeypatch.setattr("tl.tl_api.asyncio.sleep", AsyncMock())

    class _FakeLoop:
        def __init__(self) -> None:
            self.times = iter([0.0, 0.0, 0.0, 0.0, 5.0, 125.0])

        def time(self) -> float:
            return next(self.times, 5.0)

    monkeypatch.setattr("tl.tl_api.asyncio.get_running_loop", lambda: _FakeLoop())
    first_error = APIError("首次网关 504", 504)
    synthetic_error = APIError("HTTP 200 解析失败", 500, "no_image_retry")
    responses: list[object] = [
        first_error,
        synthetic_error,
        (["https://img.example/ok.png"], [], None, None),
    ]
    statuses = iter([504, 200, 200])
    perform_calls = 0

    async def perform(*_args, **kwargs):
        nonlocal perform_calls
        perform_calls += 1
        request_config = kwargs["request_config"]
        setattr(request_config, "_last_attempt_http_status", next(statuses))
        response = responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    monkeypatch.setattr(client, "_perform_request", perform)
    result = await client._make_request(
        "https://api.example/v1/generate",
        {},
        {},
        "google",
        "gemini-image",
        max_retries=3,
        total_timeout=130,
        per_retry_timeout=120,
        max_total_time=130,
        config=ApiRequestConfig(
            model="gemini-image", prompt="cat", api_type="google", api_key="key-1"
        ),
        allow_candidate_failover=True,
    )

    assert result[0] == ["https://img.example/ok.png"]
    assert synthetic_error.status_code == 500
    assert perform_calls == 3


@pytest.mark.asyncio
async def test_http_200_then_poll_connector_clears_previous_http_failure_memory(
    monkeypatch: pytest.MonkeyPatch,
):
    client = GeminiAPIClient(["key-1"])
    monkeypatch.setattr(client, "_get_session", AsyncMock(return_value=object()))
    monkeypatch.setattr("tl.tl_api.asyncio.sleep", AsyncMock())

    class _FakeLoop:
        def __init__(self) -> None:
            self.times = iter([0.0, 0.0, 0.0, 0.0, 5.0, 125.0])

        def time(self) -> float:
            return next(self.times, 5.0)

    monkeypatch.setattr("tl.tl_api.asyncio.get_running_loop", lambda: _FakeLoop())
    connector_error = aiohttp.ClientConnectorError(
        ConnectionKey("api.example", 443, False, False, None, None, None),
        OSError("connection refused"),
    )
    responses: list[object] = [
        APIError("首次网关 504", 504),
        connector_error,
        (["https://img.example/ok.png"], [], None, None),
    ]
    statuses = iter([504, 200, 200])
    perform_calls = 0

    async def perform(*_args, **kwargs):
        nonlocal perform_calls
        perform_calls += 1
        request_config = kwargs["request_config"]
        setattr(request_config, "_last_attempt_http_status", next(statuses))
        response = responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    monkeypatch.setattr(client, "_perform_request", perform)
    result = await client._make_request(
        "https://api.example/v1/generate",
        {},
        {},
        "google",
        "gemini-image",
        max_retries=3,
        total_timeout=130,
        per_retry_timeout=120,
        max_total_time=130,
        config=ApiRequestConfig(
            model="gemini-image", prompt="cat", api_type="google", api_key="key-1"
        ),
        allow_candidate_failover=True,
    )

    assert result[0] == ["https://img.example/ok.png"]
    assert perform_calls == 3


def test_http_failure_predicate_requires_a_failure_status_code():
    assert not _can_failover_after_http_failure(APIError("no task", 200, "no_image"))
    assert _can_failover_after_http_failure(APIError("bad gateway", 502, "api_error"))
    assert not _can_failover_after_http_failure(
        APIError("unknown result", 504, "outcome_unknown")
    )


def test_error_classification_keeps_transport_timeout_distinct_from_http_failure():
    client = GeminiAPIClient(["key-1"])
    assert (
        client._classify_error(
            APIError("OpenAI image result polling timed out", 504),
            "OpenAI image result polling timed out",
        )
        == "api_error"
    )
    assert client._classify_error(asyncio.TimeoutError(), "socket timeout") == "timeout"


@pytest.mark.asyncio
async def test_make_request_retries_with_sufficient_default_retry_window(
    monkeypatch: pytest.MonkeyPatch,
):
    client = GeminiAPIClient(["key-1"])
    monkeypatch.setattr(client, "_get_session", AsyncMock(return_value=object()))

    class _FakeLoop:
        def __init__(self) -> None:
            self.times = iter([0.0, 0.0, 10.0, 10.0])

        def time(self) -> float:
            return next(self.times, 10.0)

    monkeypatch.setattr("tl.tl_api.asyncio.get_running_loop", lambda: _FakeLoop())
    monkeypatch.setattr("tl.tl_api.asyncio.sleep", AsyncMock())
    first_error = APIError("temporary gateway", 500)
    perform = AsyncMock(
        side_effect=[first_error, (["https://img.example/ok.png"], [], None, None)]
    )
    monkeypatch.setattr(client, "_perform_request", perform)

    result = await client._make_request(
        "https://api.example/v1/generate",
        {},
        {},
        "google",
        "gemini-image",
        max_retries=2,
        total_timeout=120,
        max_total_time=120,
        config=ApiRequestConfig(
            model="gemini-image", prompt="cat", api_type="google", api_key="key-1"
        ),
        allow_candidate_failover=True,
    )

    assert result[0] == ["https://img.example/ok.png"]
    assert first_error.error_type == "api_error"
    assert perform.await_count == 2


@pytest.mark.asyncio
async def test_key_rotation_gets_a_retry_before_budget_failover(
    monkeypatch: pytest.MonkeyPatch,
):
    client = GeminiAPIClient(["key-1", "key-2"])
    monkeypatch.setattr(client, "_get_session", AsyncMock(return_value=object()))
    rotate_key = AsyncMock(return_value="key-2")
    monkeypatch.setattr(client, "rotate_key_for_scope", rotate_key)

    class _FakeLoop:
        def __init__(self) -> None:
            self.times = iter([0.0, 0.0, 250.0, 250.0])

        def time(self) -> float:
            return next(self.times, 250.0)

    monkeypatch.setattr("tl.tl_api.asyncio.get_running_loop", lambda: _FakeLoop())
    monkeypatch.setattr("tl.tl_api.asyncio.sleep", AsyncMock())
    headers_seen: list[dict[str, str]] = []

    async def perform(*args, **_kwargs):
        headers_seen.append(args[3])
        if len(headers_seen) == 1:
            raise APIError("unauthorized", 401)
        return (["https://img.example/ok.png"], [], None, None)

    monkeypatch.setattr(client, "_perform_request", perform)
    result = await client._make_request(
        "https://api.example/v1/generate",
        {},
        {"Authorization": "Bearer key-1"},
        "google",
        "gemini-image",
        max_retries=2,
        total_timeout=300,
        per_retry_timeout=120,
        max_total_time=300,
        config=ApiRequestConfig(
            model="gemini-image",
            prompt="cat",
            api_type="google",
            api_key="key-1",
        ),
        allow_candidate_failover=True,
    )

    assert result[0] == ["https://img.example/ok.png"]
    assert rotate_key.await_count == 1
    assert len(headers_seen) == 2
    assert headers_seen[1]["Authorization"] == "Bearer key-2"


@pytest.mark.asyncio
async def test_http_failure_memory_survives_intermediate_connector_error(
    monkeypatch: pytest.MonkeyPatch,
):
    client = GeminiAPIClient(["key-1"])
    monkeypatch.setattr(client, "_get_session", AsyncMock(return_value=object()))

    class _FakeLoop:
        def __init__(self) -> None:
            self.times = iter([0.0, 0.0, 0.0, 0.0, 0.0, 250.0])

        def time(self) -> float:
            return next(self.times, 250.0)

    monkeypatch.setattr("tl.tl_api.asyncio.get_running_loop", lambda: _FakeLoop())
    monkeypatch.setattr("tl.tl_api.asyncio.sleep", AsyncMock())
    connector_error = aiohttp.ClientConnectorError(
        ConnectionKey("api.example", 443, False, False, None, None, None),
        OSError("connection refused"),
    )
    responses: list[BaseException] = [
        APIError("首次网关 504", 504),
        connector_error,
    ]
    perform_calls = 0

    async def perform(*_args, **_kwargs):
        nonlocal perform_calls
        perform_calls += 1
        raise responses.pop(0)

    monkeypatch.setattr(client, "_perform_request", perform)
    with pytest.raises(APIError) as exc_info:
        await client._make_request(
            "https://api.example/v1/generate",
            {},
            {},
            "google",
            "gemini-image",
            max_retries=3,
            total_timeout=300,
            per_retry_timeout=120,
            max_total_time=300,
            config=ApiRequestConfig(
                model="gemini-image",
                prompt="cat",
                api_type="google",
                api_key="key-1",
            ),
            allow_candidate_failover=True,
        )

    error = exc_info.value
    assert error.error_type == "api_error"
    assert error.status_code == 504
    assert "首次网关 504" in error.message
    assert perform_calls == 2


@pytest.mark.asyncio
async def test_make_request_respects_preset_request_deadline_without_max_total_time(
    monkeypatch: pytest.MonkeyPatch,
):
    client = GeminiAPIClient(["key-1"])
    monkeypatch.setattr(client, "_get_session", AsyncMock(return_value=object()))
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    class _FakeLoop:
        def time(self) -> float:
            return 100.0

    monkeypatch.setattr("tl.tl_api.asyncio.get_running_loop", lambda: _FakeLoop())
    monkeypatch.setattr("tl.tl_api.asyncio.sleep", fake_sleep)
    perform = AsyncMock(side_effect=APIError("busy", 503, "server", retry_after=25.0))
    monkeypatch.setattr(client, "_perform_request", perform)

    config = ApiRequestConfig(
        model="gemini-image",
        prompt="cat",
        api_type="google",
        api_key="key-1",
        request_deadline=110.0,
    )
    with pytest.raises(APIError) as exc_info:
        await client._make_request(
            "https://api.example/v1/generate",
            {},
            {"x-goog-api-key": "key-1"},
            "google",
            "gemini-image",
            max_retries=3,
            max_total_time=None,
            config=config,
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.retry_after == 25.0
    assert perform.await_count == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_make_request_multi_key_skips_cooldown_on_fresh_key_but_waits_when_all_keys_limited(
    monkeypatch: pytest.MonkeyPatch,
):
    client = GeminiAPIClient(["key-1", "key-2"])
    monkeypatch.setattr(client, "_get_session", AsyncMock(return_value=object()))
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("tl.tl_api.asyncio.sleep", fake_sleep)
    perform = AsyncMock(
        side_effect=[
            APIError("k1 limited", 429, "quota", retry_after=30.0),
            APIError("k2 limited", 429, "quota", retry_after=30.0),
            (["https://img.example/ok.png"], [], None, None),
        ]
    )
    monkeypatch.setattr(client, "_perform_request", perform)

    result = await client._make_request(
        "https://api.example/v1/generate",
        {},
        {"x-goog-api-key": "key-1"},
        "google",
        "gemini-image",
        max_retries=3,
        max_total_time=120,
        config=ApiRequestConfig(
            model="gemini-image", prompt="cat", api_type="google", api_key="key-1"
        ),
    )

    assert result[0] == ["https://img.example/ok.png"]
    # 首次切到未限流的 key-2 用短退避 4s；第二次轮回已限流的 key-1 时遵循 30s 冷却。
    assert sleeps == [4.0, 30.0]


@pytest.mark.asyncio
async def test_make_request_503_with_multi_key_still_waits_retry_after(
    monkeypatch: pytest.MonkeyPatch,
):
    client = GeminiAPIClient(["key-1", "key-2"])
    monkeypatch.setattr(client, "_get_session", AsyncMock(return_value=object()))
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("tl.tl_api.asyncio.sleep", fake_sleep)
    perform = AsyncMock(
        side_effect=[
            APIError("overloaded", 503, "server", retry_after=25.0),
            (["https://img.example/ok.png"], [], None, None),
        ]
    )
    monkeypatch.setattr(client, "_perform_request", perform)

    result = await client._make_request(
        "https://api.example/v1/generate",
        {},
        {"x-goog-api-key": "key-1"},
        "google",
        "gemini-image",
        max_retries=2,
        max_total_time=120,
        config=ApiRequestConfig(
            model="gemini-image", prompt="cat", api_type="google", api_key="key-1"
        ),
    )

    assert result[0] == ["https://img.example/ok.png"]
    assert sleeps == [25.0]


@pytest.mark.asyncio
async def test_candidate_polling_preserves_last_error_retry_after():
    client = GeminiAPIClient(["fallback"])
    candidate = _Candidate(
        id="google#1",
        api_type="google",
        model="gemini-image",
        settings={"api_keys": ["k1"]},
    )
    client.set_provider_candidates([candidate])

    async def fake_single(**kwargs):
        raise APIError("quota exceeded", 429, "quota", retry_after=45.0)

    client._generate_image_single = fake_single  # type: ignore[method-assign]

    with pytest.raises(APIError) as exc_info:
        await client._generate_image_with_candidates(
            ApiRequestConfig(model="", prompt="cat", api_type="")
        )

    assert exc_info.value.status_code == 429
    assert exc_info.value.retry_after == 45.0


def test_huge_retry_delay_integers_return_none_without_overflow():
    huge = 10**400
    assert normalize_retry_after(huge) is None
    assert (
        parse_google_retry_delay(
            {
                "error": {
                    "details": [
                        {
                            "@type": "type.googleapis.com/google.rpc.RetryInfo",
                            "retryDelay": huge,
                        }
                    ]
                }
            }
        )
        is None
    )
    assert (
        parse_google_retry_delay(
            {
                "error": {
                    "details": [
                        {
                            "@type": "type.googleapis.com/google.rpc.RetryInfo",
                            "retryDelay": {"seconds": huge, "nanos": 0},
                        }
                    ]
                }
            }
        )
        is None
    )


@pytest.mark.asyncio
async def test_make_request_uses_earlier_of_preset_deadline_and_max_total_time(
    monkeypatch: pytest.MonkeyPatch,
):
    client = GeminiAPIClient(["key-1"])
    monkeypatch.setattr(client, "_get_session", AsyncMock(return_value=object()))
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    class _FakeLoop:
        def time(self) -> float:
            return 100.0

    monkeypatch.setattr("tl.tl_api.asyncio.get_running_loop", lambda: _FakeLoop())
    monkeypatch.setattr("tl.tl_api.asyncio.sleep", fake_sleep)
    perform = AsyncMock(
        side_effect=APIError("rate limited", 429, "quota", retry_after=25.0)
    )
    monkeypatch.setattr(client, "_perform_request", perform)

    # 预设截止时间（剩余 10s）早于 max_total_time（120s），不得放宽预算。
    config = ApiRequestConfig(
        model="gemini-image",
        prompt="cat",
        api_type="google",
        api_key="key-1",
        request_deadline=110.0,
    )
    with pytest.raises(APIError) as exc_info:
        await client._make_request(
            "https://api.example/v1/generate",
            {},
            {"x-goog-api-key": "key-1"},
            "google",
            "gemini-image",
            max_retries=3,
            max_total_time=120,
            config=config,
        )

    assert exc_info.value.status_code == 429
    assert exc_info.value.retry_after == 25.0
    assert config.request_deadline == 110.0
    assert perform.await_count == 1
    assert sleeps == []
