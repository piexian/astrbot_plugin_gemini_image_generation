"""供应商公网图片下载的超时配置。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

DEFAULT_DOWNLOAD_ATTEMPT_TIMEOUT = 60.0
DEFAULT_DOWNLOAD_TOTAL_TIMEOUT = 120.0


def _positive_timeout(value: Any, default: float) -> float:
    try:
        timeout = float(value)
    except (TypeError, ValueError):
        return default
    return timeout if timeout > 0 else default


def resolve_download_timeouts(
    settings: Mapping[str, Any] | None,
) -> tuple[float, float]:
    """读取候选级公网图片下载超时，返回单次尝试和总预算。"""

    values = settings if isinstance(settings, Mapping) else {}
    total_timeout = _positive_timeout(
        values.get("download_total_timeout"), DEFAULT_DOWNLOAD_TOTAL_TIMEOUT
    )
    attempt_timeout = _positive_timeout(
        values.get("download_attempt_timeout"), DEFAULT_DOWNLOAD_ATTEMPT_TIMEOUT
    )
    return min(attempt_timeout, total_timeout), total_timeout
