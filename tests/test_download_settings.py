from __future__ import annotations

from types import SimpleNamespace

import pytest

from tl.download_settings import (
    DEFAULT_DOWNLOAD_ATTEMPT_TIMEOUT,
    DEFAULT_DOWNLOAD_TOTAL_TIMEOUT,
    resolve_download_timeouts,
)
from tl.tl_api import GeminiAPIClient


def test_resolve_download_timeouts_uses_candidate_values() -> None:
    assert resolve_download_timeouts(
        {"download_attempt_timeout": 12, "download_total_timeout": 40}
    ) == (12.0, 40.0)


def test_resolve_download_timeouts_caps_attempt_to_total() -> None:
    assert resolve_download_timeouts(
        {"download_attempt_timeout": 60, "download_total_timeout": 10}
    ) == (10.0, 10.0)


def test_resolve_download_timeouts_falls_back_for_invalid_values() -> None:
    assert resolve_download_timeouts(
        {"download_attempt_timeout": 0, "download_total_timeout": "bad"}
    ) == (DEFAULT_DOWNLOAD_ATTEMPT_TIMEOUT, DEFAULT_DOWNLOAD_TOTAL_TIMEOUT)


@pytest.mark.asyncio
async def test_legacy_image_download_uses_candidate_attempt_timeout() -> None:
    seen: dict[str, object] = {}

    class Response:
        status = 503
        reason = "busy"
        headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def text(self):
            return "busy"

    class Session:
        def get(self, _url, **kwargs):
            seen.update(kwargs)
            return Response()

    client = GeminiAPIClient([])
    request_config = SimpleNamespace(
        provider_settings={
            "download_attempt_timeout": 7,
            "download_total_timeout": 20,
        }
    )

    result = await client._download_image(
        "https://example.test/image.png",
        Session(),
        request_config=request_config,
    )

    assert result == (None, None)
    timeout = seen["timeout"]
    assert timeout.total == 7.0
