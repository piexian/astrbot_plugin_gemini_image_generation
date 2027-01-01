"""LegacyClientAdapter：把注入的 legacy 客户端包装成 Router 候选 provider。

客户端以鸭子类型注入（``async generate_image(config, ...)``），本模块不
import 任何旧层实现，供配置层把现有候选逐个桥接到 Provider contract。
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from astrbot.api import logger

from ..api_types import APIError, ApiRequestConfig
from ..download_settings import download_candidate
from ..generation_scheduler import emit_generation_count
from .errors import (
    AUTH_QUERY_KEYS,
    LegacyProviderError,
    normalize_retry_after,
    redact_text,
    redact_url,
)
from .remote_fetch import _remaining
from .requests import GenerationRequest, ProviderAttempt
from .results import GenerationResult

# legacy client 无 deadline 输入时的默认总超时（秒）。
_DEFAULT_TOTAL_TIMEOUT = 120
# legacy client 内部已自重试，桥接层沿用其默认重试次数。
_LEGACY_MAX_RETRIES = 3
# 补足张数时，后续轮次比 Router 的整体 deadline 提前这么久自行收敛为部分结果；
# 否则 Router 的外层超时会连同已累积的产出一起取消。
_FILL_DEADLINE_MARGIN_SECONDS = 1.0
_FILL_ERROR_MAX_CHARS = 200


def _auth_like_url(value: str) -> bool:
    """Detect HTTP(S) image URLs carrying authentication query parameters."""
    parsed = urlsplit(value)
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    query_keys = {
        key.casefold() for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
    }
    return bool(query_keys & AUTH_QUERY_KEYS)


class LegacyClientAdapter:
    """把 legacy client 适配为 supports/normalize/build/send/parse 契约候选。"""

    def __init__(
        self,
        client: Any,
        *,
        provider: str,
        model: str,
        candidate_id: str | None = None,
        proxy: str | None = None,
        provider_settings: Mapping | None = None,
    ) -> None:
        self._client = client
        self._provider = str(provider)
        self._model = str(model)
        self._candidate_id = candidate_id
        self._proxy = proxy
        self._provider_settings = (
            dict(provider_settings) if provider_settings is not None else None
        )

    def _resolve_client(self) -> Any:
        if hasattr(self._client, "generate_image"):
            return self._client
        if callable(self._client):
            resolved = self._client()
            if resolved is not None:
                return resolved
        raise LegacyProviderError("API 客户端尚未初始化", code="client_unavailable")

    @property
    def name(self) -> str:
        return self._provider

    @property
    def route_provider(self) -> str:
        return self._provider

    @property
    def route_model(self) -> str:
        return self._model

    async def supports(self, request: GenerationRequest) -> bool:
        # 候选过滤由配置层完成，适配器一律支持。
        return True

    async def normalize(self, request: GenerationRequest) -> GenerationRequest:
        return request

    async def build_request(
        self, request: GenerationRequest, attempt: ProviderAttempt
    ) -> tuple[str, dict[str, str], Any]:
        # 首选候选沿用入口 requested_provider/model；Router 回退时改用候选自身值，
        # 否则 legacy client 会再次路由到已经失败的首选项。
        metadata = request.metadata or {}
        route_provider = attempt.context.get("candidate_provider")
        route_model = attempt.context.get("candidate_model")
        preferred = bool(attempt.context.get("candidate_preferred", True))
        requested_provider = (
            request.provider if preferred or not route_provider else str(route_provider)
        )
        requested_model = (
            request.model if preferred or not route_model else str(route_model)
        )

        def body_factory() -> ApiRequestConfig:
            # legacy client 自建请求，factory 仅为 contract 形状服务；
            # 每次调用构造新实例，保证重试时幂等重建。
            return ApiRequestConfig(
                model=requested_model or self._model,
                prompt=request.prompt,
                candidate_id=self._candidate_id,
                requested_provider=requested_provider,
                requested_model=requested_model,
                requested_candidate_id=metadata.get("requested_candidate_id"),
                route_all_candidates=bool(metadata.get("route_all_candidates", False)),
                resolution=request.resolution,
                aspect_ratio=request.aspect_ratio,
                negative_prompt=request.negative_prompt,
                quality=request.quality,
                output_format=request.output_format,
                seed=metadata.get("seed"),
                generation_settings=metadata.get("generation_settings") or None,
                watermark=request.watermark,
                reference_images=list(request.reference_images),
                proxy=self._proxy,
                provider_settings=(
                    dict(self._provider_settings)
                    if self._provider_settings is not None
                    else None
                ),
                image_count=request.image_count,
                suppress_resolution=bool(metadata.get("suppress_resolution", False)),
                enable_smart_retry=bool(metadata.get("enable_smart_retry", True)),
                request_source=request.source,
            )

        return "", {}, body_factory

    async def send(
        self,
        request: GenerationRequest,
        attempt: ProviderAttempt,
        *,
        url: str,
        headers: Mapping[str, str],
        body_factory: Any,
    ) -> Any:
        metadata = request.metadata or {}
        if metadata.get("fill_image_count") and request.image_count > 1:
            return await self._send_filling(request, attempt, body_factory)
        config = body_factory()
        remaining = _remaining(attempt.deadline_at, None)
        response, _ = await self._generate(request, config, remaining, attempt=attempt)
        # config 随返回值传出：client 在其上回写 successful_*，供 parse_response 标注。
        return response, config

    async def _generate(
        self,
        request: GenerationRequest,
        config: Any,
        remaining: float | None,
        *,
        attempt: ProviderAttempt,
        allow_router_failover: bool = True,
    ) -> tuple[Any, Any]:
        """按剩余时限生成图片，并返回响应和本轮实际使用的客户端。"""

        configured_retries = int(
            (request.metadata or {}).get("max_attempts_per_key", _LEGACY_MAX_RETRIES)
        )
        max_retries = max(configured_retries, 1)
        configured_timeout = int(
            (request.metadata or {}).get("total_timeout", _DEFAULT_TOTAL_TIMEOUT)
        )
        configured_timeout = max(configured_timeout, 1)
        if remaining is None:
            total_timeout = configured_timeout
        else:
            # 向下取整且至少 1 秒，已过期的尝试仍给 legacy client 一次机会。
            total_timeout = max(min(int(remaining), configured_timeout), 1)
        logger.debug(
            "legacy 候选 %s/%s 派发（total_timeout=%s）",
            self._provider,
            self._model,
            total_timeout,
        )
        try:
            client = self._resolve_client()
            response = await client.generate_image(
                config,
                max_retries=max_retries,
                total_timeout=total_timeout,
                per_retry_timeout=configured_timeout,
                max_total_time=(
                    max(int(remaining), 1)
                    if remaining is not None
                    else configured_timeout * 2
                ),
                allow_candidate_failover=(
                    allow_router_failover
                    and bool(attempt.context.get("has_next_candidate", False))
                ),
            )
            return response, client
        except APIError as error:
            # legacy client 内部已按密钥重试并做过候选回退，这里转为不可
            # 重试错误：Router 不再重复一轮，直接 fallback 到下一候选。
            legacy_error = self._api_error_to_legacy(error)
            logger.warning(
                "[v2] legacy APIError 转换: candidate_id=%s api_type=%s model=%s code=%s status_code=%s error_type=%s retry_after=%s error=%s",
                self._candidate_id,
                getattr(error, "api_type", None),
                self._model,
                legacy_error.code,
                getattr(error, "status_code", None),
                getattr(error, "error_type", None),
                getattr(error, "retry_after", None),
                redact_text(str(error))[:240],
            )
            raise legacy_error from error

    async def _send_filling(
        self, request: GenerationRequest, attempt: ProviderAttempt, body_factory: Any
    ) -> Any:
        """逐轮请求剩余张数，累积去重后的图片与文本，直到满额、没有新图或出错。

        首轮出错照常抛出；之后的轮次出错、没有新图或来不及（临近 deadline）都
        停下并带着已有产出返回，原因随响应交给 parse_response 记入 stats。
        """

        target = request.image_count
        urls: list[str] = []
        paths: list[str] = []
        texts: list[str] = []
        collected: dict[str, str | None] = {}
        collected_source_for_item: dict[str, str] = {}
        collected_items_by_source: dict[str, str] = {}
        config: Any = None
        fill_error: str | None = None
        consecutive_replace_only_rounds = 0
        while len(collected) < target:
            first_round = config is None
            round_config = body_factory()
            round_config.image_count = target - len(collected)
            remaining = _remaining(attempt.deadline_at, None)
            logger.debug(
                "legacy 候选 %s/%s 补图轮次: requested=%s collected=%s remaining_s=%s",
                self._provider,
                self._model,
                round_config.image_count,
                len(collected),
                remaining,
            )
            if first_round:
                response, client = await self._generate(
                    request, round_config, remaining, attempt=attempt
                )
            else:
                if remaining is not None:
                    remaining -= _FILL_DEADLINE_MARGIN_SECONDS
                    if remaining <= 0:
                        fill_error = "已临近总时限，未能补足张数"
                        break
                try:
                    response, client = await asyncio.wait_for(
                        self._generate(
                            request,
                            round_config,
                            remaining,
                            attempt=attempt,
                            allow_router_failover=False,
                        ),
                        timeout=remaining,
                    )
                except Exception as error:
                    fill_error = self._fill_error_text(error)
                    break
            source_map = getattr(round_config, "http_download_source_urls", None)
            if not isinstance(source_map, dict):
                source_map = {}
            round_urls, round_paths, round_text, _signature = response
            round_items = list(
                dict.fromkeys(
                    str(item)
                    for item in (*(round_urls or ()), *(round_paths or ()))
                    if item
                )
            )
            round_id = round_config.successful_candidate_id or self._candidate_id
            fresh: list[tuple[str, str]] = []
            round_seen_sources: set[str] = set()
            replaced_items: list[tuple[str, str]] = []
            discard_items: list[str] = []
            for item in round_items:
                if item in collected:
                    round_seen_sources.add(collected_source_for_item[item])
                    continue
                source_key = source_map.get(item, item)
                if source_key in round_seen_sources:
                    discard_items.append(item)
                    continue
                round_seen_sources.add(source_key)
                old_item = collected_items_by_source.get(source_key)
                if old_item is None and len(fresh) < target - len(collected):
                    fresh.append((item, source_key))
                elif (
                    old_item is not None
                    and not item.startswith(("http://", "https://"))
                    and not old_item.startswith(("http://", "https://"))
                    and not Path(old_item).exists()
                ):
                    replaced_items.append((old_item, item))
                else:
                    discard_items.append(item)

            # 缓存清理可能已删除首份文件，同源副本只替换原位置，不增加张数。
            for old_item, item in replaced_items:
                source_key = collected_source_for_item.pop(old_item)
                collected.pop(old_item, None)
                collected[item] = round_id
                collected_source_for_item[item] = source_key
                collected_items_by_source[source_key] = item
                for items in (urls, paths):
                    for index, value in enumerate(items):
                        if value == old_item:
                            items[index] = item

            url_items = {str(item) for item in round_urls or ()}
            for item, source_key in fresh:
                (urls if item in url_items else paths).append(item)
                collected[item] = round_id
                collected_source_for_item[item] = source_key
                collected_items_by_source[source_key] = item

            for item in discard_items:
                if (
                    item not in source_map
                    or item in collected
                    or item.startswith(("http://", "https://"))
                ):
                    continue
                try:
                    Path(item).unlink(missing_ok=True)
                except OSError as exc:
                    logger.debug(
                        "清理未交付的下载图片失败: path=%s error=%s", item, exc
                    )

            if not fresh and not replaced_items:
                if first_round:
                    # 首轮就没有图：交回原始响应，由 parse_response 按单次调用判定。
                    return response, round_config
                fill_error = "供应商未返回新的图片"
                break
            if not fresh and replaced_items:
                consecutive_replace_only_rounds += 1
            else:
                consecutive_replace_only_rounds = 0
            if round_text:
                texts.append(str(round_text))
            config = round_config
            logger.debug(
                "legacy 候选 %s/%s 补图进展: collected=%s/%s",
                self._provider,
                self._model,
                len(collected),
                target,
            )
            await emit_generation_count(
                len(collected), self._progress_stats(round_config)
            )
            if consecutive_replace_only_rounds >= 2:
                fill_error = "供应商未返回足够的新图片"
                break
        if fill_error:
            logger.info(
                "legacy 候选 %s/%s 补足提前结束（%s/%s 张）: %s",
                self._provider,
                self._model,
                len(collected),
                target,
                fill_error,
            )
        response = (urls, paths, "\n".join(texts) or None, None)
        return response, config, fill_error, collected

    def _progress_stats(self, config: Any) -> dict[str, Any]:
        return {
            "provider": getattr(config, "successful_provider", None) or self._provider,
            "model": getattr(config, "successful_model", None) or self._model,
            "alias": getattr(config, "successful_model_alias", None),
            "retry_count": getattr(config, "retry_count", 0),
        }

    @staticmethod
    def _fill_error_text(error: Exception) -> str:
        if isinstance(error, asyncio.TimeoutError):
            return "补足轮次超时"
        detail = getattr(error, "message", None) or str(error) or type(error).__name__
        return redact_text(detail)[:_FILL_ERROR_MAX_CHARS]

    @staticmethod
    def _api_error_to_legacy(error: APIError) -> LegacyProviderError:
        error_type = getattr(error, "error_type", None)
        status_code = getattr(error, "status_code", None)
        retry_after = normalize_retry_after(getattr(error, "retry_after", None))
        if error_type in ("timeout", "cancelled"):
            code = "provider_timeout"
        elif error_type == "network":
            code = "provider_network"
        elif error_type == "workspace_unavailable":
            code = "provider_workspace_unavailable"
        elif isinstance(status_code, int):
            code = f"provider_http_{status_code}"
        else:
            code = "legacy_provider_failed"
        details: dict[str, Any] = {
            "status_code": status_code,
            "error_type": error_type,
        }
        if retry_after is not None:
            details["retry_after"] = retry_after
        return LegacyProviderError(
            error.message,
            code=code,
            retryable=False,
            details=details,
        )

    async def _download_authenticated_url(
        self, value: str, *, config: ApiRequestConfig, candidate_id: str | None
    ) -> str | None:
        client = self._resolve_client()
        session_getter: Any = getattr(client, "_get_session", None)
        downloader: Any = getattr(client, "_download_image", None)
        if not callable(session_getter) or not callable(downloader):
            raise RuntimeError("legacy client 不支持图片下载")

        # 真实路由只把成功候选的标识回写到原始请求，下载时恢复该条目的网络配置。
        candidate = download_candidate(client, candidate_id)
        if candidate is not None:
            config = replace(
                config,
                candidate_id=candidate_id,
                provider_settings=candidate.settings,
                proxy=getattr(candidate, "proxy", None)
                or candidate.settings.get("proxy")
                or config.proxy,
            )
        request_proxy = getattr(config, "proxy", None) or self._proxy
        session_coro: Any = session_getter(request_proxy)
        session = await session_coro
        proxy_getter = getattr(client, "_request_http_proxy", None)
        download_proxy = (
            proxy_getter(config) if callable(proxy_getter) else request_proxy
        )
        download_coro: Any = downloader(
            value,
            session,
            use_cache=False,
            request_config=config,
            proxy=download_proxy,
        )
        downloaded = await download_coro
        local_path = (
            downloaded[1]
            if isinstance(downloaded, tuple) and len(downloaded) > 1
            else None
        )
        if not local_path or not Path(local_path).is_file():
            return None
        return str(local_path)

    async def _materialize_artifacts(
        self,
        urls: Any,
        paths: Any,
        *,
        config: ApiRequestConfig,
        candidate_ids: dict[str, str | None],
    ) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
        materialized_urls: list[Any] = []
        materialized_paths: list[Any] = []
        seen_urls: set[Any] = set()
        seen_paths: set[Any] = set()
        seen_auth_urls: set[str] = set()
        default_id = config.successful_candidate_id or self._candidate_id
        for values, source in ((urls or (), "url"), (paths or (), "path")):
            for value in values:
                if isinstance(value, str) and _auth_like_url(value):
                    if value in seen_auth_urls:
                        continue
                    seen_auth_urls.add(value)
                    try:
                        local_path = await self._download_authenticated_url(
                            value,
                            config=config,
                            candidate_id=candidate_ids.get(value, default_id),
                        )
                    except Exception as error:
                        logger.warning(
                            "legacy parse_response 认证图片下载失败，已丢弃: url=%s error=%s",
                            redact_url(value),
                            redact_text(str(error))[:240],
                        )
                        continue
                    if local_path:
                        if local_path not in seen_paths:
                            materialized_paths.append(local_path)
                            seen_paths.add(local_path)
                    else:
                        logger.warning(
                            "legacy parse_response 认证图片下载未落盘，已丢弃: url=%s",
                            redact_url(value),
                        )
                    continue
                if source == "url":
                    if value not in seen_urls:
                        materialized_urls.append(value)
                        seen_urls.add(value)
                elif value not in seen_paths:
                    materialized_paths.append(value)
                    seen_paths.add(value)
        return tuple(materialized_urls), tuple(materialized_paths)

    async def parse_response(
        self,
        response: Any,
        *,
        request: GenerationRequest,
        attempt: ProviderAttempt,
    ) -> GenerationResult:
        # 补图额外返回提前结束的原因与每张图首次生成时的候选标识。
        legacy_tuple, config, *extra = response
        fill_error = extra[0] if extra else None
        candidate_ids = extra[1] if len(extra) > 1 else {}
        # 第 4 项是思维签名（如 Gemini thoughtSignature），不是错误；
        # 忽略不持久化，避免成功结果被误判失败。
        urls, paths, text, _thought_signature = legacy_tuple

        urls, paths = await self._materialize_artifacts(
            urls, paths, config=config, candidate_ids=candidate_ids
        )
        if (request.metadata or {}).get("require_images") and not any(
            (*(urls or ()), *(paths or ()))
        ):
            # 入口要求必须有图（生成核心路径）：只有文本也算失败，与旧路径一致。
            raise LegacyProviderError(
                "供应商未返回图片", code="provider_no_image", retryable=False
            )
        if not (urls or paths) and not (text and str(text).strip()):
            raise LegacyProviderError(
                "供应商未返回图片或文本内容",
                code="provider_empty_result",
                retryable=False,
            )
        artifacts = tuple(sorted(set(urls or ()) | set(paths or ())))
        # 空 urls/paths 也返回（text-only 输出）；partial 语义由上游判定。
        # client 在本次构造的 config 上回写实际命中候选，标注优先采用回写值。
        provider = getattr(config, "successful_provider", None) or self._provider
        model = getattr(config, "successful_model", None) or self._model
        candidate_id = (
            getattr(config, "successful_candidate_id", None) or self._candidate_id
        )
        # client 只回写本次构造的 config 副本，legacy 统计字段需经 stats 带出，
        # 供 v2_bridge 回写入口 config；默认值省略键，不写 None 占位。
        stats: dict[str, Any] = {}
        retry_count = getattr(config, "retry_count", 0)
        if retry_count:
            stats["retry_count"] = retry_count
        retry_note = getattr(config, "retry_note", None)
        if retry_note:
            stats["retry_note"] = retry_note
        token_usage = getattr(config, "token_usage", None)
        if token_usage:
            stats["token_usage"] = dict(token_usage)
        model_alias = getattr(config, "successful_model_alias", None)
        if model_alias:
            stats["successful_model_alias"] = model_alias
        if fill_error:
            stats["fill_error"] = fill_error
        result = GenerationResult(
            artifacts=artifacts,
            text=text,
            provider=provider,
            model=model,
            candidate_id=candidate_id,
            archive_candidate_ids={
                item: candidate_ids[item]
                for item in artifacts
                if item in candidate_ids and item.startswith(("http://", "https://"))
            },
            attempt_count=attempt.number,
            partial=bool(fill_error),
            stats=stats,
        )
        logger.debug(
            "legacy parse_response 结果: candidate_id=%s provider=%s model=%s artifacts=%s partial=%s",
            candidate_id,
            provider,
            model,
            len(artifacts),
            bool(fill_error),
        )
        return result
