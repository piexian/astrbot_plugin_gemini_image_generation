from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from tl.api.openai_images import OpenAIImagesProvider
from tl.api_types import APIError, ApiRequestConfig
from tl.core.dispatch import dispatch_provider
from tl.core.errors import LegacyProviderError, ProviderRouteError
from tl.core.legacy_adapter import LegacyClientAdapter
from tl.core.models import Job
from tl.core.requests import GenerationRequest, ProviderAttempt
from tl.core.router import ProviderCandidate, ProviderRouter
from tl.core.states import JobState
from tl.tl_api import GeminiAPIClient


class FakeClient:
    """鸭子类型 legacy client：捕获调用入参并返回固定 4 元组。"""

    def __init__(self, response: tuple):
        self.response = response
        self.calls: list[tuple[object, dict]] = []

    async def generate_image(
        self,
        config,
        *,
        max_retries=3,
        total_timeout=120,
        per_retry_timeout=None,
        max_total_time=None,
        allow_candidate_failover=False,
    ):
        self.calls.append(
            {
                "config": config,
                "max_retries": max_retries,
                "total_timeout": total_timeout,
                "per_retry_timeout": per_retry_timeout,
                "max_total_time": max_total_time,
                "allow_candidate_failover": allow_candidate_failover,
            }
        )
        return self.response


def make_request(**overrides) -> GenerationRequest:
    values = {"prompt": "draw a cat", "source": "test"}
    values.update(overrides)
    return GenerationRequest(**values)


def make_job(request: GenerationRequest) -> Job:
    return Job(job_id="job-adapter", request=request, state=JobState.RUNNING)


@pytest.mark.asyncio
async def test_contract_via_dispatch_merges_urls_and_paths():
    urls = ["https://img.test/b.png", "https://img.test/a.png"]
    paths = ["/tmp/out/a.png", "https://img.test/a.png"]
    client = FakeClient((urls, paths, "好的", None))
    adapter = LegacyClientAdapter(
        client, provider="gemini", model="gemini-x", candidate_id="cand-1"
    )
    result = await dispatch_provider(adapter, make_job(make_request()))
    # urls+paths 去重排序。
    assert result.artifacts == (
        "/tmp/out/a.png",
        "https://img.test/a.png",
        "https://img.test/b.png",
    )
    assert result.text == "好的"
    assert result.provider == "gemini"
    assert result.model == "gemini-x"
    assert result.candidate_id == "cand-1"
    assert result.attempt_count == 1
    assert result.partial is False
    assert client.calls[0]["max_retries"] == 3
    assert client.calls[0]["allow_candidate_failover"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("has_next_candidate", [False, True])
async def test_legacy_adapter_uses_next_candidate_context_for_failover(
    has_next_candidate: bool,
):
    client = FakeClient((["u"], [], None, None))
    adapter = LegacyClientAdapter(client, provider="gemini", model="gemini-x")
    attempt = ProviderAttempt(
        number=1, context={"has_next_candidate": has_next_candidate}
    )
    request = make_request()
    url, headers, body_factory = await adapter.build_request(request, attempt)

    await adapter.send(
        request,
        attempt,
        url=url,
        headers=headers,
        body_factory=body_factory,
    )

    assert client.calls[-1]["allow_candidate_failover"] is has_next_candidate


@pytest.mark.asyncio
async def test_thought_signature_still_succeeds():
    """legacy 4 元组的第 4 项是思维签名：非空不判失败，结果照常成功。"""

    client = FakeClient((["u"], [], "好的", "signature-1"))
    adapter = LegacyClientAdapter(client, provider="gemini", model="gemini-x")
    result = await dispatch_provider(adapter, make_job(make_request()))
    assert result.artifacts == ("u",)
    assert result.text == "好的"


@pytest.mark.asyncio
async def test_empty_output_raises_non_retryable_legacy_error():
    """空产出（无图且文本为空白）报 provider_empty_result，不重试。"""

    client = FakeClient(([], [], None, None))
    adapter = LegacyClientAdapter(client, provider="gemini", model="gemini-x")
    with pytest.raises(LegacyProviderError) as exc_info:
        await dispatch_provider(adapter, make_job(make_request()))
    assert exc_info.value.retryable is False
    assert exc_info.value.code == "provider_empty_result"
    # 不可重试错误不应在 dispatch 层重复调用 legacy client。
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_text_only_result_succeeds_without_require_images():
    """未声明 require_images（命令快捷路径）：只有文本仍按成功返回。"""

    client = FakeClient(([], [], "只有文本", None))
    adapter = LegacyClientAdapter(client, provider="gemini", model="gemini-x")

    for metadata in ({}, {"require_images": False}):
        result = await dispatch_provider(
            adapter, make_job(make_request(metadata=metadata))
        )
        assert result.artifacts == ()
        assert result.text == "只有文本"


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["只有文本", None])
async def test_require_images_rejects_results_without_any_image(text):
    """require_images（生成核心路径）：没有图片就失败，哪怕带了文本；不重试。"""

    client = FakeClient(([], [], text, None))
    adapter = LegacyClientAdapter(client, provider="gemini", model="gemini-x")
    request = make_request(metadata={"require_images": True})

    with pytest.raises(LegacyProviderError) as exc_info:
        await dispatch_provider(adapter, make_job(request))

    assert exc_info.value.code == "provider_no_image"
    assert exc_info.value.retryable is False
    assert exc_info.value.message == "供应商未返回图片"
    assert len(client.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        (["https://img.test/a.png"], [], None, None),
        ([], ["/tmp/out/a.png"], "带文本", None),
    ],
)
async def test_require_images_accepts_results_with_an_image(response):
    client = FakeClient(response)
    adapter = LegacyClientAdapter(client, provider="gemini", model="gemini-x")
    request = make_request(metadata={"require_images": True})

    result = await dispatch_provider(adapter, make_job(request))

    assert result.artifacts == tuple(sorted({*response[0], *response[1]}))


class _FailingClient:
    """按预设异常失败的 legacy client，统计调用次数。"""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    async def generate_image(self, config, **kwargs):
        self.calls += 1
        raise self.error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("api_error", "expected_code"),
    [
        (APIError("上游超时", None, "timeout"), "provider_timeout"),
        (APIError("已取消", None, "cancelled"), "provider_timeout"),
        (APIError("网络异常", None, "network"), "provider_network"),
        (
            APIError("工作区不可用", None, "workspace_unavailable"),
            "provider_workspace_unavailable",
        ),
        (APIError("限流", 429, None), "provider_http_429"),
        (APIError("未知失败"), "legacy_provider_failed"),
    ],
)
async def test_api_error_maps_to_non_retryable_legacy_error(api_error, expected_code):
    """旧客户端 APIError 按类型/状态码映射 code，转不可重试并保留原因链。"""

    client = _FailingClient(api_error)
    adapter = LegacyClientAdapter(client, provider="gemini", model="gemini-x")
    with pytest.raises(LegacyProviderError) as exc_info:
        await dispatch_provider(adapter, make_job(make_request()))
    assert exc_info.value.code == expected_code
    assert exc_info.value.retryable is False
    assert exc_info.value.__cause__ is api_error
    # legacy client 内部已重试过，Router/dispatch 不再重复调用。
    assert client.calls == 1


@pytest.mark.asyncio
async def test_deadline_converted_to_total_timeout():
    client = FakeClient((["u"], [], None, None))
    adapter = LegacyClientAdapter(client, provider="gemini", model="gemini-x")
    request = make_request()

    future = datetime.now(timezone.utc) + timedelta(seconds=59.9)
    await adapter.send(
        request,
        ProviderAttempt(number=1, deadline_at=future),
        url="",
        headers={},
        body_factory=lambda: None,
    )
    assert client.calls[-1]["total_timeout"] == 59

    past = datetime.now(timezone.utc) - timedelta(seconds=5)
    await adapter.send(
        request,
        ProviderAttempt(number=1, deadline_at=past),
        url="",
        headers={},
        body_factory=lambda: None,
    )
    assert client.calls[-1]["total_timeout"] >= 1

    await adapter.send(
        request,
        ProviderAttempt(number=1, deadline_at=None),
        url="",
        headers={},
        body_factory=lambda: None,
    )
    assert client.calls[-1]["total_timeout"] == 120


@pytest.mark.asyncio
async def test_config_mapping_and_fresh_instances_per_factory_call():
    client = FakeClient((["u"], [], None, None))
    settings = {"api_type": "openai"}
    adapter = LegacyClientAdapter(
        client,
        provider="gemini",
        model="gemini-x",
        candidate_id="cand-9",
        proxy="http://proxy.test:7890",
        provider_settings=settings,
    )
    request = make_request(
        image_count=2,
        resolution="2K",
        aspect_ratio="16:9",
        negative_prompt="blurry",
        quality="high",
        output_format="webp",
        watermark=False,
        reference_images=("/tmp/a.png", "/tmp/b.png"),
    )
    url, headers, body_factory = await adapter.build_request(
        request, ProviderAttempt(number=1)
    )
    assert url == ""
    assert headers == {}
    first = body_factory()
    second = body_factory()
    assert first is not second

    await adapter.send(
        request,
        ProviderAttempt(number=1),
        url=url,
        headers=headers,
        body_factory=body_factory,
    )
    config = client.calls[-1]["config"]
    assert config.model == "gemini-x"
    assert config.prompt == "draw a cat"
    assert config.reference_images == ["/tmp/a.png", "/tmp/b.png"]
    assert config.candidate_id == "cand-9"
    assert config.candidate_id == "cand-9"
    # requested_* 只来自入口请求（此处未指定 → 全量轮询），适配器标注不外泄。
    assert config.requested_provider is None
    assert config.requested_model is None
    assert config.resolution == "2K"
    assert config.aspect_ratio == "16:9"
    assert config.negative_prompt == "blurry"
    assert config.quality == "high"
    assert config.output_format == "webp"
    assert config.watermark is False
    assert config.proxy == "http://proxy.test:7890"
    assert config.provider_settings == {"api_type": "openai"}
    assert config.image_count == 2


@pytest.mark.asyncio
async def test_send_returns_config_pair_and_parse_prefers_writeback():
    client = FakeClient((["u"], [], None, None))
    adapter = LegacyClientAdapter(
        client, provider="gemini", model="gemini-x", candidate_id="cand-1"
    )
    request = make_request()
    attempt = ProviderAttempt(number=1)
    url, headers, body_factory = await adapter.build_request(request, attempt)
    response = await adapter.send(
        request,
        attempt,
        url=url,
        headers=headers,
        body_factory=body_factory,
    )
    # send 返回 (legacy 4 元组, config) 二元组。
    assert isinstance(response, tuple)
    legacy_tuple, config = response
    assert legacy_tuple == (["u"], [], None, None)

    # client 在 config 上回写 successful_* 时，parse_response 标注采用回写值。
    config.successful_provider = "openai"
    config.successful_model = "gpt-image-2"
    config.successful_candidate_id = "cand-real"
    result = await adapter.parse_response(response, request=request, attempt=attempt)
    assert result.provider == "openai"
    assert result.model == "gpt-image-2"
    assert result.candidate_id == "cand-real"

    # 未回写时回退适配器自身标注。
    adapter2 = LegacyClientAdapter(client, provider="gemini", model="gemini-x")
    url2, headers2, body_factory2 = await adapter2.build_request(request, attempt)
    response2 = await adapter2.send(
        request,
        attempt,
        url=url2,
        headers=headers2,
        body_factory=body_factory2,
    )
    result2 = await adapter2.parse_response(response2, request=request, attempt=attempt)
    assert result2.provider == "gemini"
    assert result2.model == "gemini-x"
    assert result2.candidate_id is None


@pytest.mark.asyncio
async def test_parse_response_collects_legacy_stats_writeback():
    client = FakeClient((["u"], [], None, None))
    adapter = LegacyClientAdapter(client, provider="gemini", model="gemini-x")
    request = make_request()
    attempt = ProviderAttempt(number=1)
    url, headers, body_factory = await adapter.build_request(request, attempt)
    response = await adapter.send(
        request, attempt, url=url, headers=headers, body_factory=body_factory
    )
    # client 在 config 副本上回写 legacy 统计字段，parse_response 经 stats 带出。
    _, config = response
    config.retry_count = 2
    config.retry_note = "上游 429 后重试成功"
    config.token_usage = {"prompt_tokens": 10, "total_tokens": 30}
    config.successful_model_alias = "别名"
    result = await adapter.parse_response(response, request=request, attempt=attempt)
    assert result.stats == {
        "retry_count": 2,
        "retry_note": "上游 429 后重试成功",
        "token_usage": {"prompt_tokens": 10, "total_tokens": 30},
        "successful_model_alias": "别名",
    }


@pytest.mark.asyncio
async def test_parse_response_omits_default_stats_fields():
    client = FakeClient((["u"], [], None, None))
    adapter = LegacyClientAdapter(client, provider="gemini", model="gemini-x")
    result = await dispatch_provider(adapter, make_job(make_request()))
    # 字段为默认值（0/None）时省略键，无 None 占位。
    assert result.stats == {}


@pytest.mark.asyncio
async def test_routing_pins_and_legacy_knobs_flow_from_request():
    """requested_* 路由与 legacy 专属开关只从请求透传，适配器哨兵不得进 config。"""
    client = FakeClient((["u"], [], None, None))
    adapter = LegacyClientAdapter(client, provider="legacy", model="auto")
    request = make_request(
        provider="doubao",
        model="doubao-seedream-4",
        metadata={"suppress_resolution": True, "enable_smart_retry": False},
    )
    attempt = ProviderAttempt(number=1)
    url, headers, body_factory = await adapter.build_request(request, attempt)
    await adapter.send(
        request, attempt, url=url, headers=headers, body_factory=body_factory
    )
    config = client.calls[-1]["config"]
    assert config.requested_provider == "doubao"
    assert config.requested_model == "doubao-seedream-4"
    assert config.model == "doubao-seedream-4"
    assert config.suppress_resolution is True
    assert config.enable_smart_retry is False

    # 无固定时 requested_* 为 None（全量轮询），legacy 开关回落默认值。
    plain = make_request()
    url2, headers2, factory2 = await adapter.build_request(plain, attempt)
    await adapter.send(
        plain, attempt, url=url2, headers=headers2, body_factory=factory2
    )
    config2 = client.calls[-1]["config"]
    assert config2.requested_provider is None
    assert config2.requested_model is None
    assert config2.model == "auto"
    assert config2.suppress_resolution is False
    assert config2.enable_smart_retry is True


@pytest.mark.asyncio
async def test_retry_limits_and_timeout_are_transmitted():
    client = FakeClient((["u"], [], None, None))
    adapter = LegacyClientAdapter(client, provider="gemini", model="gemini-x")
    request = make_request(metadata={"max_attempts_per_key": 7, "total_timeout": 9})
    attempt = ProviderAttempt(number=1)
    url, headers, factory = await adapter.build_request(request, attempt)
    await adapter.send(request, attempt, url=url, headers=headers, body_factory=factory)

    assert client.calls[-1]["max_retries"] == 7
    assert client.calls[-1]["total_timeout"] == 9
    assert client.calls[-1]["per_retry_timeout"] == 9


@pytest.mark.asyncio
async def test_fallback_candidate_gets_its_own_route_values():
    client = FakeClient((["u"], [], None, None))
    adapter = LegacyClientAdapter(client, provider="beta", model="beta-x")
    request = make_request(provider="alpha", model="alpha-x")
    attempt = ProviderAttempt(
        number=1,
        context={
            "candidate_provider": "beta",
            "candidate_model": "beta-x",
            "candidate_preferred": False,
        },
    )
    _, _, factory = await adapter.build_request(request, attempt)
    config = factory()
    assert config.requested_provider == "beta"
    assert config.requested_model == "beta-x"
    assert config.model == "beta-x"


class SequenceClient:
    """按轮次返回不同结果，记录每轮请求张数。"""

    def __init__(self, responses, source_maps=None):
        self.responses = list(responses)
        self.source_maps = list(source_maps or [])
        self.counts = []
        self.failover_flags = []

    async def generate_image(self, config, **kwargs):
        self.counts.append(config.image_count)
        self.failover_flags.append(kwargs.get("allow_candidate_failover"))
        if self.source_maps:
            config.http_download_source_urls.clear()
            config.http_download_source_urls.update(self.source_maps.pop(0))
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


async def run_fill(client, target=3, enabled=True):
    adapter = LegacyClientAdapter(client, provider="gemini", model="gemini-x")
    metadata = {"fill_image_count": enabled, "require_images": True}
    return await dispatch_provider(
        adapter, make_job(make_request(image_count=target, metadata=metadata))
    )


@pytest.mark.asyncio
async def test_fill_image_count_accumulates_until_target():
    client = SequenceClient(
        [(["a"], [], "第一轮", None), (["b", "c"], [], "第二轮", None)]
    )

    result = await run_fill(client)

    assert result.artifacts == ("a", "b", "c")
    assert result.text == "第一轮\n第二轮"
    assert result.partial is False
    assert client.counts == [3, 2]


@pytest.mark.asyncio
async def test_fill_later_round_disables_router_candidate_failover():
    client = SequenceClient([(["a"], [], None, None), APIError("后续失败", 504)])
    adapter = LegacyClientAdapter(client, provider="gemini", model="gemini-x")
    request = make_request(
        image_count=2,
        metadata={"fill_image_count": True, "require_images": True},
    )
    attempt = ProviderAttempt(number=1, context={"has_next_candidate": True})
    url, headers, body_factory = await adapter.build_request(request, attempt)

    await adapter.send(
        request,
        attempt,
        url=url,
        headers=headers,
        body_factory=body_factory,
    )

    assert client.failover_flags == [True, False]
    assert client.counts == [2, 1]


@pytest.mark.asyncio
async def test_fill_image_count_stops_when_no_new_image():
    client = SequenceClient([(["a"], [], None, None), (["a"], [], None, None)])

    result = await run_fill(client)

    assert result.artifacts == ("a",)
    assert result.partial is True
    assert result.stats["fill_error"] == "供应商未返回新的图片"
    assert client.counts == [3, 2]


@pytest.mark.asyncio
async def test_fill_image_count_preserves_output_after_later_error():
    client = SequenceClient(
        [(["a"], [], None, None), APIError("后续限流", 429, "rate_limit")]
    )

    result = await run_fill(client)

    assert result.artifacts == ("a",)
    assert result.partial is True
    assert "后续限流" in result.stats["fill_error"]
    assert client.counts == [3, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [asyncio.CancelledError, RuntimeError])
async def test_fill_cleans_download_on_cancellation_but_keeps_partial_result(
    tmp_path, error_type
):
    first = tmp_path / "first.png"
    first.write_bytes(b"first")
    failure = error_type("补图中断")
    client = SequenceClient(
        [([str(first)], [str(first)], None, None), failure],
        source_maps=[{str(first): "http://img/first.png"}],
    )

    if error_type is asyncio.CancelledError:
        with pytest.raises(asyncio.CancelledError) as exc:
            await run_fill(client, target=2)
        assert exc.value is failure
        assert not first.exists()
    else:
        result = await run_fill(client, target=2)
        assert result.partial
        assert result.stats["fill_error"] == "补图中断"
        assert result.artifacts == (str(first),)
        assert first.read_bytes() == b"first"
    assert client.counts == [2, 1]


@pytest.mark.asyncio
async def test_fill_image_count_first_error_is_not_downgraded():
    client = SequenceClient([APIError("首次失败", 500, "server")])

    with pytest.raises(LegacyProviderError, match="首次失败"):
        await run_fill(client)

    assert client.counts == [3]


@pytest.mark.asyncio
async def test_fill_image_count_disabled_keeps_single_call():
    client = SequenceClient([(["a"], [], None, None)])

    result = await run_fill(client, enabled=False)

    assert result.artifacts == ("a",)
    assert result.partial is False
    assert client.counts == [3]


@pytest.mark.asyncio
async def test_fill_image_count_deduplicates_and_truncates():
    client = SequenceClient([(["a", "a", "b", "c"], [], None, None)])

    result = await run_fill(client, target=2)

    assert result.artifacts == ("a", "b")
    assert result.partial is False
    assert client.counts == [2]


@pytest.mark.asyncio
@pytest.mark.parametrize("with_new_image", [False, True])
async def test_fill_image_count_deduplicates_http_source_across_rounds(
    tmp_path, monkeypatch, with_new_image
):
    client = GeminiAPIClient([])
    a = "http://img/a.png?x=1&amp;y=2#1"
    same = "http://img/a.png?x=1&y=2#2"
    b = "http://img/b.png"
    second_round = [{"url": a, "revised_prompt": "补图"}, {"url": b}]
    rounds = iter([[{"url": a}], second_round if with_new_image else [{"url": same}]])
    first, new = tmp_path / "a.png", tmp_path / "b.png"
    counts = []
    downloaded = []

    async def download(url, session, **kwargs):
        downloaded.append(url)
        path = new if url == b else first
        if path.exists():
            raise APIError("一次性链接已失效", 403)
        path.write_text(url)
        return str(path), str(path)

    async def generate(config, **kwargs):
        counts.append(config.image_count)
        # 模拟候选使用本轮配置的浅拷贝解析响应。
        return await OpenAIImagesProvider().parse_response(
            client=client,
            response_data={"data": next(rounds)},
            session=object(),
            request_config=replace(config),
        )

    monkeypatch.setattr(client, "_download_image", download)
    monkeypatch.setattr(client, "generate_image", generate)
    result = await run_fill(lambda: client, target=2)

    assert counts == [2, 1]
    assert first.read_text() == a
    if with_new_image:
        assert downloaded == [a, b]
        assert set(result.artifacts) == {str(first), str(new)}
        assert new.read_text() == b
        assert result.text == "修订提示词: 补图"
        assert not result.partial
    else:
        assert downloaded == [a]
        assert result.artifacts == (str(first),)
        assert result.partial
        assert result.stats.get("fill_error")


@pytest.mark.asyncio
async def test_fill_removes_surplus_proxied_https_download(tmp_path, monkeypatch):
    client = GeminiAPIClient([])
    downloaded = []

    async def download(url, session, **kwargs):
        path = tmp_path / f"{len(downloaded)}.png"
        path.write_text(url)
        downloaded.append(path)
        return str(path), str(path)

    async def generate(config, **kwargs):
        return await OpenAIImagesProvider().parse_response(
            client=client,
            response_data={"data": [{"url": "https://img/a.png"}] * 3},
            session=object(),
            request_config=replace(config, proxy="http://proxy.test:8080"),
        )

    monkeypatch.setattr(client, "_download_image", download)
    monkeypatch.setattr(client, "generate_image", generate)
    result = await run_fill(client, target=2)

    first, second, surplus = downloaded
    assert result.artifacts == (str(first), str(second))
    assert not result.partial
    assert first.is_file() and second.is_file()
    assert not surplus.exists()


@pytest.mark.asyncio
async def test_fill_removes_only_duplicate_and_surplus_http_downloads(tmp_path):
    first, duplicate, new, extra, local = (
        tmp_path / name for name in ("a.png", "copy.png", "b.png", "c.png", "local.png")
    )
    for path in (first, duplicate, new, extra, local):
        path.write_bytes(b"image")
    client = SequenceClient(
        [([str(first)], [first, duplicate, new, extra, local], None, None)],
        source_maps=[
            {
                str(first): "http://img/a.png",
                str(duplicate): "http://img/a.png",
                str(new): "http://img/b.png",
                str(extra): "http://img/c.png",
            }
        ],
    )

    result = await run_fill(client, target=2)

    assert client.counts == [2]
    assert result.artifacts == (str(first), str(new))
    assert not result.partial
    assert first.is_file() and new.is_file()
    assert not duplicate.exists() and not extra.exists()
    assert local.read_bytes() == b"image"


@pytest.mark.asyncio
async def test_fill_matches_http_sources_after_merging_repeated_urls_and_paths(
    tmp_path,
):
    first, duplicate, new = (tmp_path / name for name in ("p1.png", "p2.png", "p3.png"))
    for path in (first, duplicate, new):
        path.write_bytes(b"image")
    direct = "https://img/direct.png"
    a, b = "http://img/a.png", "http://img/b.png"
    client = SequenceClient(
        [
            ([direct, direct, str(first)], [first], None, None),
            ([str(new), str(duplicate)], [duplicate, new, first], None, None),
        ],
        source_maps=[{str(first): a}, {str(duplicate): a, str(new): b}],
    )

    result = await run_fill(client, target=3)

    assert client.counts == [3, 1]
    assert set(result.artifacts) == {direct, str(first), str(new)}
    assert first.is_file() and new.is_file()
    assert not duplicate.exists()


@pytest.mark.asyncio
async def test_studio_route_fields_flow_without_candidate_filtering():
    client = FakeClient((["u"], [], None, None))
    adapter = LegacyClientAdapter(client, provider="legacy", model="auto")
    settings = {"size": "1024x1024"}
    request = make_request(
        candidate_id="studio#1",
        metadata={
            "requested_candidate_id": "studio#1",
            "route_all_candidates": True,
            "seed": 42,
            "generation_settings": settings,
        },
    )

    result = await dispatch_provider(adapter, make_job(request))

    assert result.artifacts == ("u",)
    config = client.calls[-1]["config"]
    assert config.candidate_id is None
    assert config.requested_candidate_id == "studio#1"
    assert config.route_all_candidates is True
    assert config.seed == 42
    assert config.generation_settings == settings


@pytest.mark.asyncio
async def test_fill_reports_generated_count_and_legacy_stats(monkeypatch):
    client = SequenceClient([(["a"], [], None, None), (["b"], [], None, None)])
    calls = []

    async def emit(count, stats):
        calls.append((count, stats))

    monkeypatch.setattr("tl.core.legacy_adapter.emit_generation_count", emit)

    result = await run_fill(client, target=2)

    assert result.artifacts == ("a", "b")
    assert [count for count, _ in calls] == [1, 2]
    assert calls[-1][1] == {
        "provider": "gemini",
        "model": "gemini-x",
        "alias": None,
        "retry_count": 0,
    }


@pytest.mark.asyncio
async def test_api_error_preserves_retry_after_in_legacy_error_details():
    api_error = APIError("限流", 429, "quota", retry_after=35.0)
    adapter = LegacyClientAdapter(
        _FailingClient(api_error), provider="gemini", model="gemini-x"
    )
    with pytest.raises(LegacyProviderError) as exc_info:
        await dispatch_provider(adapter, make_job(make_request()))
    assert exc_info.value.code == "provider_http_429"
    assert exc_info.value.details["retry_after"] == 35.0


@pytest.mark.asyncio
async def test_api_error_preserves_outcome_unknown_for_router_terminal_detection():
    api_error = APIError(
        "图片已生成但下载失败",
        200,
        "outcome_unknown",
        retryable=False,
    )
    first_client = _FailingClient(api_error)
    second_client = _FailingClient(APIError("不应调用", None, "api_error"))
    router = ProviderRouter(
        [
            ProviderCandidate(
                LegacyClientAdapter(
                    first_client, provider="openai_images", model="gpt-image-2"
                ),
                "first",
            ),
            ProviderCandidate(
                LegacyClientAdapter(
                    second_client, provider="openai_images", model="gpt-image-2"
                ),
                "second",
            ),
        ],
        max_attempts=1,
        backoff=0,
    )

    with pytest.raises(ProviderRouteError) as exc_info:
        await router.execute(make_request())

    assert exc_info.value.code == "terminal_error"
    assert first_client.calls == 1
    assert second_client.calls == 0
    cause = exc_info.value.__cause__
    assert isinstance(cause, LegacyProviderError)
    assert cause.details["error_type"] == "outcome_unknown"
    assert cause.retryable is False


@pytest.mark.asyncio
async def test_http_retry_budget_failure_falls_back_through_v2_legacy_adapter(
    monkeypatch: pytest.MonkeyPatch,
):
    legacy_client = GeminiAPIClient(["key-a"])
    http_errors = [
        APIError("OpenAI image result polling timed out", 504),
        APIError("OpenAI image result polling timed out", 504),
    ]
    responses: list[object] = list(http_errors)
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

    monkeypatch.setattr(legacy_client, "_get_session", get_session)
    monkeypatch.setattr(legacy_client, "_perform_request", perform)
    monkeypatch.setattr("tl.tl_api.asyncio.sleep", no_sleep)

    class RetryingLegacyClient:
        async def generate_image(self, config, **kwargs):
            return await legacy_client._make_request(
                "https://provider.test/v1",
                {},
                {},
                "openai_images",
                "gpt-image-1",
                max_retries=kwargs["max_retries"],
                total_timeout=kwargs["total_timeout"],
                per_retry_timeout=kwargs["per_retry_timeout"],
                max_total_time=kwargs["max_total_time"],
                config=config,
                allow_candidate_failover=kwargs["allow_candidate_failover"],
            )

    fallback_client = FakeClient((["fallback-image"], [], None, None))
    router = ProviderRouter(
        [
            ProviderCandidate(
                LegacyClientAdapter(
                    RetryingLegacyClient(),
                    provider="openai_images",
                    model="gpt-image-1",
                    candidate_id="first",
                ),
                "first",
            ),
            ProviderCandidate(
                LegacyClientAdapter(
                    fallback_client,
                    provider="google",
                    model="gemini-image",
                    candidate_id="second",
                ),
                "second",
            ),
        ],
        max_attempts=1,
        backoff=0,
    )

    result = await router.execute(
        make_request(metadata={"max_attempts_per_key": 2, "total_timeout": 1}),
        deadline_at=datetime.now(timezone.utc) + timedelta(seconds=10),
    )

    assert result.artifacts == ("fallback-image",)
    assert result.provider == "google"
    assert result.candidate_id == "second"
    assert [error.error_type for error in http_errors] == ["api_error", "api_error"]
    assert perform_calls == 2
    assert len(fallback_client.calls) == 1
    assert fallback_client.calls[0]["allow_candidate_failover"] is False


@pytest.mark.asyncio
async def test_http_download_source_map_mutations_propagate_across_wait_for_tasks(
    tmp_path, monkeypatch
):
    client = GeminiAPIClient([])
    round_config = ApiRequestConfig(model="gpt-image-2", prompt="test")
    shared = round_config.http_download_source_urls

    async def download(url, session, **kwargs):
        path = tmp_path / url.rsplit("/", 1)[-1]
        path.write_bytes(b"image")
        return str(path), str(path)

    monkeypatch.setattr(client, "_download_image", download)
    for name in ("a.png", "b.png"):
        url = f"http://img/{name}"
        parse = OpenAIImagesProvider().parse_response(
            client=client,
            response_data={"data": [{"url": url}]},
            session=object(),
            request_config=replace(round_config),
        )
        await asyncio.wait_for(asyncio.create_task(parse), timeout=3)
        assert round_config.http_download_source_urls is shared
        assert shared == {str(tmp_path / name): url}


@pytest.mark.asyncio
async def test_send_filling_source_dedup_survives_replace_and_wait_for_tasks(tmp_path):
    adapter = LegacyClientAdapter(
        object(), provider="openai_images", model="gpt-image-2"
    )
    p1 = tmp_path / "a1.png"
    p2 = tmp_path / "a2_dup.png"
    p3 = tmp_path / "b1.png"
    rounds = []

    class SharingFakeClient:
        async def generate_image(self, config, **kwargs):
            # Spawn an inner task on a shallow replace(config) copy to mirror production execution.
            async def body():
                inner = replace(config)
                rounds.append(inner.image_count)
                inner.http_download_source_urls.clear()
                if len(rounds) == 1:
                    p1.write_bytes(b"img-a")
                    inner.http_download_source_urls[str(p1)] = "http://img/a.png"
                    return [], [str(p1)], None, None
                p2.write_bytes(b"img-a-dup")
                p3.write_bytes(b"img-b")
                inner.http_download_source_urls[str(p2)] = "http://img/a.png"
                inner.http_download_source_urls[str(p3)] = "http://img/b.png"
                return [], [str(p2), str(p3)], None, None

            return await asyncio.create_task(body())

    adapter._resolve_client = lambda: SharingFakeClient()

    request = make_request(
        image_count=2, metadata={"fill_image_count": True, "total_timeout": 30}
    )
    attempt = ProviderAttempt(number=1)
    attempt = replace(
        attempt, deadline_at=datetime.now(timezone.utc) + timedelta(seconds=20)
    )
    url, headers, factory = await adapter.build_request(request, attempt)
    response, _config, fill_error, collected = await adapter._send_filling(
        request, attempt, factory
    )

    urls, paths, _text, _sig = response
    delivered = list(urls) + list(paths)
    assert rounds == [2, 1], f"unexpected round image counts: {rounds}"
    assert len(delivered) == 2
    assert str(p1) in delivered and str(p3) in delivered
    assert str(p2) not in delivered
    assert p1.exists() and p3.exists()
    assert not p2.exists(), "duplicate-source new local copy should be cleaned up"


@pytest.mark.asyncio
async def test_fill_wait_for_timeout_returns_collected_partial_not_cancelled():
    adapter = LegacyClientAdapter(
        object(), provider="openai_images", model="gpt-image-2"
    )
    state = {"round": 0}

    async def gen2(request, config, remaining, *, attempt, allow_router_failover=False):
        state["round"] += 1
        if state["round"] == 1:
            return ["http://img/a.png"], ["http://img/a.png"], None, None
        raise asyncio.TimeoutError("fill round timed out")

    adapter._generate = gen2
    request = make_request(
        image_count=2, metadata={"fill_image_count": True, "total_timeout": 30}
    )
    attempt = ProviderAttempt(number=1)
    url, headers, factory = await adapter.build_request(request, attempt)
    response, _cfg, fill_error, _collected = await adapter._send_filling(
        request, attempt, factory
    )
    urls, paths, _, _ = response
    assert len(list(urls) + list(paths)) == 1
    assert fill_error
