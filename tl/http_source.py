"""HTTP 图片来源键归一化（纯标准库）。"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

_UNRESERVED_PCT = frozenset(
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
)


def http_source_key(url: str) -> str:
    """归一化 HTTP 来源键：去一层 &amp;、主机小写、去默认 80 端口、去 fragment、统一未保留字符编码。"""
    clean = url.replace("&amp;", "&")
    try:
        parts = urlsplit(clean.strip())
        scheme = parts.scheme.lower()
        if scheme not in ("http", "https"):
            return clean
        host = (parts.hostname or "").lower()
        host_fmt = f"[{host}]" if ":" in host else host
        port = parts.port
        netloc = (
            f"{host_fmt}:{port}"
            if port and not (scheme == "http" and port == 80)
            else host_fmt
        )
        if parts.username:
            netloc = f"{parts.username}@{netloc}"

        def _norm_pct(match: re.Match[str]) -> str:
            val = int(match.group(1), 16)
            return chr(val) if val in _UNRESERVED_PCT else "%" + match.group(1).upper()

        path = re.sub(r"%([0-9A-Fa-f]{2})", _norm_pct, parts.path) or "/"
        query = f"?{parts.query}" if parts.query else ""
        return f"{scheme}://{netloc}{path}{query}"
    except ValueError:
        return clean
