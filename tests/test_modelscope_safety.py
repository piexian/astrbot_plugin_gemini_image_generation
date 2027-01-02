from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from tl.api.modelscope import ModelScopeProvider, _is_edit_model
from tl.api_types import APIError, ApiRequestConfig
from tl.plugin_config import ConfigLoader, ProviderCandidate
from tl.provider_capabilities import candidate_reference_limit
from tl.provider_hooks import modelscope_edit_capability
from tl.tl_api import GeminiAPIClient


class _FakeResponse:
    def __init__(self, status: int, body: str) -> None:
        self.status = status
        self.headers: dict[str, str] = {}
        self._body = body

    async def text(self) -> str:
        return self._body

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeSession:
    def __init__(
        self,
        *,
        post_responses: list[tuple[int, str]] | None = None,
        get_responses: list[tuple[int, str]] | None = None,
    ) -> None:
        self.post_responses = list(post_responses or [])
        self.get_responses = list(get_responses or [])
        self.post_calls: list[dict[str, Any]] = []
        self.get_calls: list[dict[str, Any]] = []

    def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.post_calls.append({"url": url, **kwargs})
        status, body = self.post_responses.pop(0)
        return _FakeResponse(status, body)

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.get_calls.append({"url": url, **kwargs})
        status, body = self.get_responses.pop(0)
        return _FakeResponse(status, body)


def _config(
    candidate_id: str | None = None,
    *,
    api_type: str = "modelscope",
    api_key: str | None = "token",
    model: str = "Qwen/Qwen-Image-2.1-Turbo",
    api_base: str | None = "https://example.test",
    provider_settings: dict[str, Any] | None = None,
    **overrides: Any,
) -> ApiRequestConfig:
    values: dict[str, Any] = {
        "model": model,
        "prompt": "画一只猫",
        "api_type": api_type,
        "api_key": api_key,
        "candidate_id": candidate_id,
        "api_base": api_base,
        "resolution": "1K",
        "aspect_ratio": "1:1",
        "provider_settings": provider_settings or {"model": model},
    }
    values.update(overrides)
    return ApiRequestConfig(**values)


def _client_with_pools() -> GeminiAPIClient:
    client = GeminiAPIClient(["fallback"])
    client._candidate_key_pools = {
        "modelscope#1": ["tok-shared"],
        "modelscope#2": ["tok-shared"],
        "modelscope#3": ["tok-other"],
    }
    return client


@pytest.mark.asyncio
async def test_modelscope_semaphore_is_shared_by_token_pool() -> None:
    client = _client_with_pools()
    first = _config("modelscope#1", api_key=None, provider_settings={})
    second = _config("modelscope#2", api_key=None, provider_settings={})
    other = _config("modelscope#3", api_key=None, provider_settings={})

    async with client._candidate_concurrency_guard(first):
        assert set(client._candidate_semaphores) == {"tok-shared"}
        shared = client._candidate_semaphores["tok-shared"]
        assert isinstance(shared, asyncio.Semaphore)
        assert shared._value == 0

    assert shared._value == 1
    async with client._candidate_concurrency_guard(second):
        assert client._candidate_semaphores["tok-shared"] is shared
        assert shared._value == 0

    async with client._candidate_concurrency_guard(first):
        async with client._candidate_concurrency_guard(other):
            assert set(client._candidate_semaphores) == {"tok-shared", "tok-other"}
            assert client._candidate_semaphores["tok-shared"]._value == 0
            assert client._candidate_semaphores["tok-other"]._value == 0


@pytest.mark.asyncio
async def test_same_token_serializes_complete_candidate_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client_with_pools()
    entered: list[str | None] = []
    first_entered = asyncio.Event()
    release_first = asyncio.Event()

    async def inner(**kwargs: Any) -> tuple[list[str], list[str], None, None]:
        config = kwargs["config"]
        entered.append(config.candidate_id)
        if len(entered) == 1:
            first_entered.set()
            await asyncio.wait_for(release_first.wait(), timeout=2)
        return [], ["https://example.com/x.png"], None, None

    monkeypatch.setattr(client, "_generate_image_single_inner", inner)
    first = asyncio.create_task(
        client._generate_image_single(
            _config("modelscope#1"), max_retries=1, total_timeout=10
        )
    )
    second = asyncio.create_task(
        client._generate_image_single(
            _config("modelscope#2"), max_retries=1, total_timeout=10
        )
    )
    await asyncio.wait_for(first_entered.wait(), timeout=2)
    await asyncio.sleep(0.05)
    assert entered == ["modelscope#1"]

    release_first.set()
    await asyncio.gather(first, second)
    assert sorted(entered) == ["modelscope#1", "modelscope#2"]


@pytest.mark.asyncio
async def test_different_tokens_can_run_in_parallel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client_with_pools()
    entered: list[str | None] = []
    both_entered = asyncio.Event()
    release = asyncio.Event()

    async def inner(**kwargs: Any) -> tuple[list[str], list[str], None, None]:
        entered.append(kwargs["config"].candidate_id)
        if len(entered) == 2:
            both_entered.set()
        await asyncio.wait_for(release.wait(), timeout=2)
        return [], ["https://example.com/x.png"], None, None

    monkeypatch.setattr(client, "_generate_image_single_inner", inner)
    tasks = [
        asyncio.create_task(
            client._generate_image_single(
                _config(candidate_id), max_retries=1, total_timeout=10
            )
        )
        for candidate_id in ("modelscope#1", "modelscope#3")
    ]
    await asyncio.wait_for(both_entered.wait(), timeout=2)
    assert len(entered) == 2
    release.set()
    await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_overlapping_token_pools_share_each_token_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = GeminiAPIClient(["fallback"])
    client._candidate_key_pools = {
        "modelscope#1": ["K1", "K2"],
        "modelscope#2": ["K1", "K3"],
    }
    entered: list[str | None] = []
    first_entered = asyncio.Event()
    release_first = asyncio.Event()

    async def inner(**kwargs: Any) -> tuple[list[str], list[str], None, None]:
        entered.append(kwargs["config"].candidate_id)
        if len(entered) == 1:
            first_entered.set()
            await asyncio.wait_for(release_first.wait(), timeout=2)
        return [], ["https://example.com/x.png"], None, None

    monkeypatch.setattr(client, "_generate_image_single_inner", inner)
    tasks = [
        asyncio.create_task(
            client._generate_image_single(
                _config(candidate_id), max_retries=1, total_timeout=10
            )
        )
        for candidate_id in ("modelscope#1", "modelscope#2")
    ]
    await asyncio.wait_for(first_entered.wait(), timeout=2)
    await asyncio.sleep(0.05)
    assert entered == ["modelscope#1"]

    release_first.set()
    await asyncio.gather(*tasks)
    assert sorted(entered) == ["modelscope#1", "modelscope#2"]


@pytest.mark.asyncio
async def test_modelscope_endpoint_spelling_does_not_split_token_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = GeminiAPIClient(["fallback"])
    shared_settings = {
        "model": "Qwen/Qwen-Image-2.1-Turbo",
        "api_keys": ["tok-same"],
    }
    entered: list[str | None] = []
    first_entered = asyncio.Event()
    release_first = asyncio.Event()

    async def inner(**kwargs: Any) -> tuple[list[str], list[str], None, None]:
        entered.append(kwargs["config"].candidate_id)
        if len(entered) == 1:
            first_entered.set()
            await asyncio.wait_for(release_first.wait(), timeout=2)
        return [], ["https://example.com/x.png"], None, None

    monkeypatch.setattr(client, "_generate_image_single_inner", inner)
    first = asyncio.create_task(
        client._generate_image_single(
            _config(
                "modelscope#base-a",
                api_base="https://api-inference.modelscope.cn",
                provider_settings=shared_settings,
            ),
            max_retries=1,
            total_timeout=10,
        )
    )
    await asyncio.wait_for(first_entered.wait(), timeout=2)
    waiting = [
        asyncio.create_task(
            client._generate_image_single(
                _config(
                    candidate_id,
                    api_base=api_base,
                    provider_settings=shared_settings,
                ),
                max_retries=1,
                total_timeout=10,
            )
        )
        for candidate_id, api_base in (
            ("modelscope#base-b", "https://api-inference.modelscope.cn/v1/"),
            ("modelscope#base-c", None),
        )
    ]
    await asyncio.sleep(0.05)
    assert entered == ["modelscope#base-a"]

    release_first.set()
    await asyncio.gather(first, *waiting)
    assert sorted(entered) == [
        "modelscope#base-a",
        "modelscope#base-b",
        "modelscope#base-c",
    ]


class _ReferenceClient:
    @staticmethod
    def _request_has_proxy(request_config: Any) -> bool:
        return False

    @staticmethod
    def _request_http_proxy(request_config: Any) -> None:
        return None


def _patch_session(
    monkeypatch: pytest.MonkeyPatch, client: GeminiAPIClient, session: _FakeSession
) -> None:
    async def get_session(_proxy: str | None = None) -> _FakeSession:
        return session

    monkeypatch.setattr(client, "_get_session", get_session)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "message", "expected"),
    [
        (429, "We have to rate limit you for model Qwen/Qwen-Image-2.1-Turbo.", False),
        (503, "user queue is full", False),
        (500, "temporary server error", None),
    ],
)
async def test_modelscope_submission_error_retry_classification(
    status: int, message: str, expected: bool | None
) -> None:
    provider = ModelScopeProvider()
    with pytest.raises(APIError) as exc_info:
        await provider.parse_response(
            client=_ReferenceClient(),
            response_data={"errors": {"message": message}},
            session=object(),  # type: ignore[arg-type]
            http_status=status,
            request_config=_config("modelscope#1"),
        )
    assert exc_info.value.status_code == status
    assert exc_info.value.retryable is expected


@pytest.mark.asyncio
async def test_submission_429_reaches_retry_loop_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(
        post_responses=[
            (429, json.dumps({"errors": {"message": "rate limit"}})),
        ]
    )
    client = _client_with_pools()
    _patch_session(monkeypatch, client, session)
    config = _config("modelscope#1", api_key="tok-shared")

    with pytest.raises(APIError) as exc_info:
        await client._generate_image_single(
            config, max_retries=3, total_timeout=10, allow_candidate_failover=False
        )

    assert exc_info.value.status_code == 429
    assert exc_info.value.retryable is False
    assert len(session.post_calls) == 1


@pytest.mark.asyncio
async def test_modelscope_non_json_429_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(post_responses=[(429, "Too Many Requests (rate limit)")] * 3)
    client = _client_with_pools()
    _patch_session(monkeypatch, client, session)

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("tl.tl_api.asyncio.sleep", no_sleep)
    with pytest.raises(APIError) as exc_info:
        await client._generate_image_single(
            _config("modelscope#1", api_key="tok-shared"),
            max_retries=3,
            total_timeout=10,
            allow_candidate_failover=False,
        )

    assert exc_info.value.status_code == 429
    assert exc_info.value.retryable is False
    assert len(session.post_calls) == 1


@pytest.mark.asyncio
async def test_non_json_429_keeps_generic_provider_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(post_responses=[(429, "Too Many Requests (rate limit)")] * 3)
    client = GeminiAPIClient(["fallback"])
    _patch_session(monkeypatch, client, session)

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("tl.tl_api.asyncio.sleep", no_sleep)
    with pytest.raises(APIError) as exc_info:
        await client._make_request(
            "https://example.test/v1/images/generations",
            {},
            {},
            "google",
            "gemini-image",
            max_retries=3,
            total_timeout=10,
        )

    assert exc_info.value.status_code == 429
    assert exc_info.value.retryable is None
    assert len(session.post_calls) == 3


@pytest.mark.asyncio
async def test_modelscope_rate_limit_skips_other_modelscope_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(
        post_responses=[
            (429, json.dumps({"errors": {"message": "rate limit"}})),
        ]
    )
    client = GeminiAPIClient(["fallback"])
    candidates = [
        ProviderCandidate(
            id="modelscope#1",
            api_type="modelscope",
            settings={
                "api_keys": ["K1"],
                "model": "Qwen/Qwen-Image-2.1-Turbo",
                "api_base": "https://example.test/ms1",
            },
        ),
        ProviderCandidate(
            id="modelscope#2",
            api_type="modelscope",
            settings={
                "api_keys": ["K2"],
                "model": "Qwen/Qwen-Image-2.1-Turbo",
                "api_base": "https://example.test/ms2",
            },
        ),
        ProviderCandidate(
            id="google#1",
            api_type="google",
            settings={"api_keys": ["G"], "model": "gemini-image"},
        ),
    ]
    client.set_provider_candidates(candidates)
    _patch_session(monkeypatch, client, session)
    original = client._generate_image_single

    async def generate_single(**kwargs: Any) -> tuple[list[str], list[str], None, None]:
        config = kwargs["config"]
        if config.api_type == "google":
            return ["https://example.com/fallback.png"], [], None, None
        return await original(**kwargs)

    monkeypatch.setattr(client, "_generate_image_single", generate_single)
    result = await client._generate_image_with_candidates(
        _config(api_type="", api_key=None, provider_settings={}),
        max_retries=3,
        total_timeout=10,
    )

    assert result[0] == ["https://example.com/fallback.png"]
    assert len(session.post_calls) == 1


@pytest.mark.asyncio
async def test_modelscope_queue_full_503_skips_other_modelscope_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(
        post_responses=[
            (503, json.dumps({"errors": {"message": "user queue is full"}})),
            (503, json.dumps({"errors": {"message": "user queue is full"}})),
        ]
    )
    client = GeminiAPIClient(["fallback"])
    candidates = [
        ProviderCandidate(
            id="modelscope#1",
            api_type="modelscope",
            settings={
                "api_keys": ["K1"],
                "model": "Qwen/Qwen-Image-2.1-Turbo",
                "api_base": "https://example.test/ms1",
            },
        ),
        ProviderCandidate(
            id="modelscope#2",
            api_type="modelscope",
            settings={
                "api_keys": ["K2"],
                "model": "Qwen/Qwen-Image-2.1-Turbo",
                "api_base": "https://example.test/ms2",
            },
        ),
        ProviderCandidate(
            id="google#1",
            api_type="google",
            settings={"api_keys": ["G"], "model": "gemini-image"},
        ),
    ]
    client.set_provider_candidates(candidates)
    _patch_session(monkeypatch, client, session)
    original = client._generate_image_single

    async def generate_single(**kwargs: Any) -> tuple[list[str], list[str], None, None]:
        config = kwargs["config"]
        if config.api_type == "google":
            return ["https://example.com/fallback.png"], [], None, None
        return await original(**kwargs)

    monkeypatch.setattr(client, "_generate_image_single", generate_single)
    result = await client._generate_image_with_candidates(
        _config(api_type="", api_key=None, provider_settings={}),
        max_retries=3,
        total_timeout=10,
    )

    assert result[0] == ["https://example.com/fallback.png"]
    assert len(session.post_calls) == 1


@pytest.mark.asyncio
async def test_poll_rate_limit_retries_same_task_without_resubmitting() -> None:
    session = _FakeSession(
        get_responses=[
            (429, json.dumps({"errors": {"message": "rate limit"}})),
            (
                200,
                json.dumps(
                    {
                        "task_status": "SUCCEED",
                        "output_images": ["https://example.com/done.png"],
                    }
                ),
            ),
        ]
    )
    config = _config(
        "modelscope#1",
        provider_settings={
            "model": "Qwen/Qwen-Image-2.1-Turbo",
            "poll_interval": 0.01,
            "poll_timeout": 5,
        },
    )

    result = await ModelScopeProvider().parse_response(
        client=_ReferenceClient(),
        response_data={"task_id": "task-1"},
        session=session,  # type: ignore[arg-type]
        api_base=config.api_base,
        http_status=200,
        request_config=config,
    )

    assert result[:2] == (["https://example.com/done.png"], [])
    assert len(session.get_calls) == 2
    assert [call["url"] for call in session.get_calls] == [
        "https://example.test/v1/tasks/task-1",
        "https://example.test/v1/tasks/task-1",
    ]


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("Qwen/Qwen-Image-Edit", True),
        ("Qwen/Qwen-Image-Edit-2509", True),
        ("Qwen/Qwen-Image-Edit-2511", True),
        ("Qwen/Qwen-Image-2.1", True),
        ("QWEN/QWEN-IMAGE-2.1", True),
        ("black-forest-labs/FLUX.2-klein-9B", True),
        ("black-forest-labs/FLUX.2-klein-4B", True),
        ("black-forest-labs/FLUX.2-klein-base-9B", True),
        ("Qwen/Qwen-Image-2.1-Turbo", False),
        ("qwen/qwen-image-2.1-UC-fp8", False),
        ("Tongyi-MAI/Z-Image-Turbo", False),
        ("Qwen/Qwen-Image", False),
        ("Qwen/Qwen-Image-2512", False),
        ("", False),
    ],
)
def test_modelscope_edit_gates_share_one_source(model: str, expected: bool) -> None:
    assert _is_edit_model(model) is expected
    assert modelscope_edit_capability({"model": model}) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    [
        "Qwen/Qwen-Image-2.1",
        "black-forest-labs/FLUX.2-klein-9B",
    ],
)
async def test_verified_edit_models_build_reference_payload(model: str) -> None:
    request = await ModelScopeProvider().build_request(
        client=_ReferenceClient(),
        config=_config(
            model=model,
            provider_settings={"model": model},
            reference_images=["https://example.com/a.png"],
            image_input_mode="url",
        ),
    )

    assert request.payload["image_url"] == ["https://example.com/a.png"]
    assert request.payload["size"]


@pytest.mark.asyncio
async def test_turbo_rejects_reference_image_as_non_retryable() -> None:
    with pytest.raises(APIError) as exc_info:
        await ModelScopeProvider().build_request(
            client=_ReferenceClient(),
            config=_config(
                model="Qwen/Qwen-Image-2.1-Turbo",
                provider_settings={"model": "Qwen/Qwen-Image-2.1-Turbo"},
                reference_images=["https://example.com/a.png"],
                image_input_mode="url",
            ),
        )

    assert exc_info.value.error_type == "invalid_reference_image"
    assert exc_info.value.retryable is False


def test_modelscope_schema_and_candidate_capabilities_are_aligned() -> None:
    schema = json.loads(
        (Path(__file__).resolve().parents[1] / "_conf_schema.json").read_text(
            encoding="utf-8"
        )
    )

    def find_template(node: Any) -> dict[str, Any] | None:
        if isinstance(node, dict):
            if node.get("description") == "ModelScope（魔搭社区）":
                return node
            for child in node.values():
                found = find_template(child)
                if found is not None:
                    return found
        elif isinstance(node, list):
            for child in node:
                found = find_template(child)
                if found is not None:
                    return found
        return None

    template = find_template(schema)
    assert template is not None
    items = template["items"]
    assert items["model"]["default"] == "Qwen/Qwen-Image-2.1-Turbo"
    assert "Qwen" not in items["model"]["hint"]
    assert "FLUX" not in items["model"]["hint"]
    assert "Qwen" not in items["max_reference_images"]["hint"]
    assert "FLUX" not in items["max_reference_images"]["hint"]

    def load_candidate(model: str) -> ProviderCandidate:
        config = ConfigLoader(
            {
                "provider_settings": {
                    "provider_polling": ["modelscope"],
                    "provider_overrides": [
                        {
                            "__template_key": "modelscope",
                            "model": model,
                            "api_keys": ["test-key"],
                        }
                    ],
                }
            }
        ).load()
        assert not config.provider_config_errors
        return config.provider_candidates[0]

    edit_candidate = load_candidate("Qwen/Qwen-Image-2.1")
    plain_candidate = load_candidate("Qwen/Qwen-Image-2.1-Turbo")
    assert edit_candidate.supports_image_edit is True
    assert candidate_reference_limit(edit_candidate) >= 1
    assert plain_candidate.supports_image_edit is False
    assert candidate_reference_limit(plain_candidate) == 0


@pytest.mark.asyncio
async def test_non_json_queue_full_503_does_not_retry_or_strike_next_modelscope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(post_responses=[(503, "user queue is full")] * 3)
    client = _client_with_pools()
    _patch_session(monkeypatch, client, session)

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("tl.tl_api.asyncio.sleep", no_sleep)
    with pytest.raises(APIError) as exc_info:
        await client._generate_image_single(
            _config("modelscope#1", api_key="tok-shared"),
            max_retries=3,
            total_timeout=10,
            allow_candidate_failover=False,
        )

    assert exc_info.value.retryable is False
    assert "队列已满" in exc_info.value.message
    assert len(session.post_calls) == 1

    session = _FakeSession(post_responses=[(503, "user queue is full")] * 6)
    client = GeminiAPIClient(["fallback"])
    candidates = [
        ProviderCandidate(
            id="modelscope#1",
            api_type="modelscope",
            settings={
                "api_keys": ["K1"],
                "model": "Qwen/Qwen-Image-2.1-Turbo",
                "api_base": "https://example.test/ms1",
            },
        ),
        ProviderCandidate(
            id="modelscope#2",
            api_type="modelscope",
            settings={
                "api_keys": ["K2"],
                "model": "Qwen/Qwen-Image-2.1-Turbo",
                "api_base": "https://example.test/ms2",
            },
        ),
        ProviderCandidate(
            id="google#1",
            api_type="google",
            settings={"api_keys": ["G"], "model": "gemini-image"},
        ),
    ]
    client.set_provider_candidates(candidates)
    _patch_session(monkeypatch, client, session)
    original = client._generate_image_single

    async def generate_single(**kwargs: Any) -> tuple[list[str], list[str], None, None]:
        config = kwargs["config"]
        if config.api_type == "google":
            return ["https://example.com/fallback.png"], [], None, None
        return await original(**kwargs)

    monkeypatch.setattr(client, "_generate_image_single", generate_single)
    result = await client._generate_image_with_candidates(
        _config(api_type="", api_key=None, provider_settings={}),
        max_retries=3,
        total_timeout=10,
    )

    assert result[0] == ["https://example.com/fallback.png"]
    assert len(session.post_calls) == 1


@pytest.mark.asyncio
async def test_empty_pool_falls_back_to_client_default_keys_without_bypassing_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = GeminiAPIClient(["fallback"])
    client.api_keys = ["tok-default-shared"]
    client._candidate_key_pools = {}
    entered: list[str | None] = []
    first_entered = asyncio.Event()
    release_first = asyncio.Event()

    async def inner(**kwargs: Any) -> tuple[list[str], list[str], None, None]:
        candidate_id = kwargs["config"].candidate_id
        entered.append(candidate_id)
        if len(entered) == 1:
            first_entered.set()
            await asyncio.wait_for(release_first.wait(), timeout=2)
        return [], ["https://example.com/x.png"], None, None

    monkeypatch.setattr(client, "_generate_image_single_inner", inner)
    tasks = [
        asyncio.create_task(
            client._generate_image_single(
                _config(candidate_id, api_key=None, provider_settings={}),
                max_retries=1,
                total_timeout=10,
            )
        )
        for candidate_id in ("modelscope#c1", "modelscope#c2")
    ]
    await asyncio.wait_for(first_entered.wait(), timeout=2)
    await asyncio.sleep(0.05)
    assert entered == ["modelscope#c1"]

    release_first.set()
    await asyncio.gather(*tasks)
    assert sorted(entered) == ["modelscope#c1", "modelscope#c2"]

    client.api_keys = []
    entered.clear()
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    tasks = [
        asyncio.create_task(
            client._generate_image_single(
                _config("modelscope#empty", api_key=None, provider_settings={}),
                max_retries=1,
                total_timeout=10,
            )
        )
        for _ in range(2)
    ]
    await asyncio.wait_for(first_entered.wait(), timeout=2)
    await asyncio.sleep(0.05)
    assert entered == ["modelscope#empty"]

    release_first.set()
    await asyncio.gather(*tasks)
    assert entered == ["modelscope#empty", "modelscope#empty"]


@pytest.mark.asyncio
async def test_non_json_429_uppercase_api_type_is_non_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(post_responses=[(429, "Too Many Requests (rate limit)")] * 3)
    client = _client_with_pools()
    _patch_session(monkeypatch, client, session)

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("tl.tl_api.asyncio.sleep", no_sleep)
    with pytest.raises(APIError) as exc_info:
        await client._generate_image_single(
            _config("modelscope#1", api_type="MODELSCOPE", api_key="tok-shared"),
            max_retries=3,
            total_timeout=10,
            allow_candidate_failover=False,
        )

    assert exc_info.value.status_code == 429
    assert exc_info.value.retryable is False
    assert len(session.post_calls) == 1
