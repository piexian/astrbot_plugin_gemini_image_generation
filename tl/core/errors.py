"""调度领域错误。

错误对象只携带可公开的 code/message/retryable 元数据，避免把 provider
配置或 API key 原文带入 WebUI、历史记录或日志序列化结果。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
from collections.abc import Mapping
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_SENSITIVE_KEY_PARTS = (
    "api_key",
    "apikey",
    "secret",
    "token",
    "password",
    "authorization",
    "credential",
)
MAX_METADATA_BYTES = 64 * 1024
# artifact URL/query 解析在进入持久化前受资源边界约束。
MAX_ARTIFACT_URL_CHARS = 4_096
MAX_ARTIFACT_QUERY_CHARS = 2_048
MAX_ARTIFACT_QUERY_FIELDS = 128
MAX_EVENT_DATA_BYTES = 32 * 1024
MAX_ARTIFACTS = 256
_URL_RE = re.compile(r"https?://[^\s<>'\"]+", re.IGNORECASE)
_CREDENTIAL_RE = re.compile(
    r"(?i)([\"']?(?:authorization|api[_-]?key|token|secret|password)[\"']?\s*[:=]\s*[\"']?(?:bearer\s+)?)([^\"'\s,;}]+)"
)

# 认证类 query 参数名；集中维护，供 artifact 持久化与 LLM 输出边界共用。
AUTH_QUERY_KEYS = frozenset(
    {
        "key",
        "token",
        "access_token",
        "sig",
        "signature",
        "expires",
        "api_key",
        "apikey",
        "x-api-key",
        "x-goog-api-key",
        "googleaccessid",
        "x-goog-algorithm",
        "x-goog-credential",
        "x-goog-date",
        "x-goog-expires",
        "x-goog-signedheaders",
        "x-goog-signature",
        "x-amz-algorithm",
        "x-amz-credential",
        "x-amz-date",
        "x-amz-expires",
        "x-amz-security-token",
        "x-amz-signature",
        "x-amz-signedheaders",
    }
)


def _clean_netloc(parsed: Any) -> str:
    netloc = parsed.hostname
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port:
        netloc += f":{port}"
    return netloc


def redact_url(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return value
    return urlunsplit((parsed.scheme, _clean_netloc(parsed), parsed.path, "", ""))


def redact_text(value: Any) -> str:
    text = str(value or "")
    text = _URL_RE.sub(lambda match: redact_url(match.group(0)), text)
    return _CREDENTIAL_RE.sub(r"\1***", text)


def normalize_retry_after(value: Any) -> float | None:
    """将上游或限流器返回的等待秒数规范化为正有限浮点数。"""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        seconds = float(value)
    except OverflowError:
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return seconds


def redact_artifact_reference(value: Any) -> str:
    """artifact 引用脱敏：本地路径转摘要，HTTP(S) URL 只移除认证 query、fragment 与 userinfo。"""

    reference = str(value or "")
    if (
        reference.lower().startswith(("http://", "https://"))
        and len(reference) > MAX_ARTIFACT_URL_CHARS
    ):
        raise ValueError(f"artifact URL 超过 {MAX_ARTIFACT_URL_CHARS} 字符限制")
    parsed = urlsplit(reference)
    if parsed.scheme.lower() in {"http", "https"} and parsed.hostname:
        if len(parsed.query) > MAX_ARTIFACT_QUERY_CHARS:
            raise ValueError(
                f"artifact URL query 超过 {MAX_ARTIFACT_QUERY_CHARS} 字符限制"
            )
        try:
            query_items = parse_qsl(
                parsed.query,
                keep_blank_values=True,
                max_num_fields=MAX_ARTIFACT_QUERY_FIELDS,
            )
        except ValueError as exc:
            raise ValueError(
                f"artifact URL query 字段数超过 {MAX_ARTIFACT_QUERY_FIELDS} 限制"
            ) from exc
        query = urlencode(
            [
                (key, item)
                for key, item in query_items
                if key.casefold() not in AUTH_QUERY_KEYS
            ]
        )
        return urlunsplit(
            (parsed.scheme, _clean_netloc(parsed), parsed.path, query, "")
        )
    reference = redact_text(reference)
    parsed = urlsplit(reference)
    if parsed.scheme.lower() == "file" or os.path.isabs(reference):
        digest = hashlib.sha256(reference.encode("utf-8", "replace")).hexdigest()
        return f"artifact:{digest[:32]}"
    return reference


def bounded_json(value: Any, *, limit: int, field_name: str) -> Any:
    safe = redact_sensitive(value)
    try:
        encoded = json.dumps(safe, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field_name} 必须是可序列化 JSON") from exc
    if len(encoded.encode("utf-8")) > limit:
        raise ValueError(f"{field_name} 超过 {limit} 字节限制")
    return safe


def redact_sensitive(value: Any, *, key: str | None = None) -> Any:
    """递归移除将要进入 API/历史对象的凭据原文。"""

    normalized_key = str(key or "").lower().replace("-", "_")
    if normalized_key and any(part in normalized_key for part in _SENSITIVE_KEY_PARTS):
        return "***"
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {
            str(item_key): redact_sensitive(item_value, key=str(item_key))
            for item_key, item_value in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_sensitive(item) for item in value]
    return value


class CoreError(Exception):
    """所有核心领域错误的基类。"""

    code = "core_error"
    retryable: bool | None = None

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        retryable: bool | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = str(message)
        self.message = redact_text(self.message)
        if code is not None:
            self.code = str(code)
        if retryable is not None:
            self.retryable = retryable
        self.details = dict(details or {})

    def to_storage_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "code": self.code,
            "message": redact_text(self.message),
        }
        if self.retryable is not None:
            result["retryable"] = self.retryable
        if self.details:
            result["details"] = redact_sensitive(self.details)
        return result

    def to_public_dict(self) -> dict[str, Any]:
        return self.to_storage_dict()

    def to_log_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": redact_text(self.message)}

    def as_dict(self) -> dict[str, Any]:
        """返回适合 API 的错误信封，不暴露异常 repr 或 secrets。"""

        return self.to_public_dict()


class InvalidRequestError(CoreError):
    code = "invalid_request"
    retryable = False


class StudioBusyError(CoreError):
    code = "studio_busy"
    retryable = False


class QueueFullError(CoreError):
    code = "queue_full"
    retryable = True


class QuotaExceededError(CoreError):
    """submit 准入时额度不足（或会话/名单校验拒绝），不可重试。"""

    code = "quota_exceeded"
    retryable = False


class ServiceClosedError(CoreError):
    code = "service_closed"
    retryable = False


class BatchAllFailedError(CoreError):
    """批量父 Job 的全部子 Job 都没有产出。"""

    code = "batch_all_failed"
    retryable = False


class JobStoreWriteCancelledError(asyncio.CancelledError):
    """Cancellation delivered after a database operation has finished.

    Catch at the write call to inspect ``outcome`` and ``result``/``error``.
    ``failed`` reports the original operation error; it does not claim that a
    failed COMMIT was rolled back. A broken store must be reopened to inspect it.
    """

    def __init__(
        self,
        *args: Any,
        outcome: Literal["committed", "failed"],
        result: Any = None,
        error: BaseException | None = None,
    ) -> None:
        super().__init__(*args)
        self.outcome = outcome
        self.result = result
        self.error = error


class JobNotFoundError(CoreError):
    code = "job_not_found"
    retryable = False


class JobDeletionError(CoreError):
    code = "job_deletion_blocked"
    retryable = False


class RecoveryRequiredError(CoreError):
    code = "recovery_required"
    retryable = False


class CheckpointBusyError(CoreError):
    code = "checkpoint_busy"
    retryable = True


class StaleJobError(CoreError):
    code = "stale_job"
    retryable = False


class JobCancelledError(CoreError):
    code = "job_cancelled"
    retryable = False


class StateTransitionError(CoreError):
    code = "invalid_state_transition"
    retryable = False


class LeaseError(CoreError):
    code = "lease_error"
    retryable = False


class ProviderRouteError(CoreError):
    """Router 候选链全部失败后的聚合错误；details 携带逐候选结果。"""

    code = "provider_route_failed"


class NoSupportedProviderError(ProviderRouteError):
    code = "no_supported_provider"
    retryable = False


class PathPolicyError(CoreError):
    """本地路径或远端地址未通过 PathPolicy 安全校验。"""

    code = "path_policy_rejected"
    retryable = False


class RemoteFetchError(CoreError):
    """RemoteFetchService 抓取失败的基类（网络/HTTP 层）。"""

    code = "remote_fetch_failed"
    retryable = True


class RemoteFetchBodyTooLargeError(RemoteFetchError):
    """远端响应体超过 max_body_bytes 上限。"""

    code = "remote_body_too_large"
    retryable = False


class RemoteFetchTimeoutError(RemoteFetchError):
    """远端抓取连接或总时长超过 deadline。"""

    code = "remote_fetch_timeout"
    retryable = True


class RemoteFetchTooManyRedirectsError(RemoteFetchError):
    """远端重定向跳数超过上限。"""

    code = "remote_too_many_redirects"
    retryable = False


class RemoteFetchRejectedError(PathPolicyError):
    """抓取目标（含重定向跳）被 PathPolicy 拒绝。"""

    code = "remote_fetch_rejected"
    retryable = False


class ReferenceResolveError(CoreError):
    """参考图输入无法解析（形态识别、读取、解码或格式识别失败）。"""

    code = "reference_resolve_failed"
    retryable = False


class ReferenceAccessDeniedError(CoreError):
    """参考图句柄的请求者与登记时不一致（越权解析）。"""

    code = "reference_access_denied"
    retryable = False


class ReferenceTooLargeError(CoreError):
    """参考图超过字节或像素上限。"""

    code = "reference_too_large"
    retryable = False


class ReferenceTimeoutError(CoreError):
    """参考图解析超过 deadline。"""

    code = "reference_timeout"
    retryable = True


class LegacyProviderError(CoreError):
    """legacy client 返回 error 的适配层错误。

    legacy client 内部已自重试，因此标记不可重试：Router 不再重复重试，
    该错误直接触发 fallback 到下一候选；终态错误类型（cancelled/timeout/
    outcome_unknown）除外，Router 中止全部候选以防重复生成。
    """

    code = "legacy_provider_failed"
    retryable = False
