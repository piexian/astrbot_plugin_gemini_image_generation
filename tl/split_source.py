"""在切图前按字节和像素上限解析图片来源。"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from astrbot.api import logger

from .core.errors import RemoteFetchBodyTooLargeError, RemoteFetchError, redact_text
from .core.remote_fetch import RemoteFetchService
from .file_uri import file_uri_to_path
from .reference_image import build_reference_image_headers, is_qq_image_host
from .split_limits import (
    MAX_SOURCE_BYTES,
    InvalidSplitImage,
    SplitLimitError,
    check_bytes,
    check_header,
    read_split_image,
    run_split_worker,
)
from .tl_utils import get_temp_dir


def _save_source(data: bytes, manual: bool) -> str:
    check_header(data, manual=manual)
    path = get_temp_dir() / f"cut_{uuid4().hex}.png"
    path.write_bytes(data)
    return str(path)


def _resolve_local(source: str, manual: bool) -> str:
    if len(source) < 4096 and not source.startswith(("base64://", "data:")):
        path = file_uri_to_path(source) or Path(source)
        if len(path.name) <= 255 and path.is_file():
            read_split_image(str(path), manual=manual)
            return str(path)

    offset = len("base64://") if source.startswith("base64://") else 0
    if source.startswith("data:image/"):
        delimiter = source.find(";base64,")
        if delimiter == -1:
            raise InvalidSplitImage()
        offset = delimiter + len(";base64,")
    padding = 2 if source.endswith("==") else int(source.endswith("="))
    check_bytes((len(source) - offset) * 3 // 4 - padding)
    payload = source[offset:]
    try:
        data = base64.b64decode(payload, validate=True)
    except ValueError as exc:
        raise InvalidSplitImage() from exc
    return _save_source(data, manual)


async def _fetch_source(url: str, api_client, manual: bool) -> bytes:
    host = urlsplit(url).hostname or ""
    qq = is_qq_image_host(host)
    session = None
    proxy = None
    if not qq and api_client is not None:
        session = await api_client._get_session()
        proxy = api_client._http_proxy
    headers = build_reference_image_headers(host, for_qq=qq)
    headers["Accept"] = (
        "image/png,image/jpeg,image/webp,image/gif,image/*;q=0.8,*/*;q=0.5"
    )
    fetcher = RemoteFetchService(max_body_bytes=MAX_SOURCE_BYTES)
    try:
        return await fetcher.fetch(
            url,
            session=session,
            proxy=proxy,
            headers=headers,
            deadline_at=datetime.now(timezone.utc) + timedelta(seconds=30),
            probe=partial(check_header, manual=manual, partial=True),
        )
    except RemoteFetchBodyTooLargeError as exc:
        raise SplitLimitError("切图文件不能超过 16 MiB，请缩小图片后重试。") from exc


async def resolve_split_source_to_path(
    source: str,
    *,
    image_input_mode: str = "force_base64",
    api_client=None,
    download_qq_image_fn=None,
    logger_obj=None,
    manual: bool = False,
) -> str | None:
    """先限量读取并检查尺寸，再交给视觉模型或本地切图。"""
    try:
        source = source.strip()
        if source.startswith(("http://", "https://")):
            source = source.replace("&amp;", "&")
            if download_qq_image_fn and is_qq_image_host(
                urlsplit(source).hostname or ""
            ):
                source = await download_qq_image_fn(source) or source
        if source.startswith(("http://", "https://")):
            data = await _fetch_source(source, api_client, manual)
            return await run_split_worker(_save_source, data, manual)
        return await run_split_worker(_resolve_local, source, manual)
    except SplitLimitError:
        raise
    except (OSError, ValueError, RemoteFetchError) as exc:
        logger.warning(f"切图源图读取失败: {redact_text(exc)[:240]}")
        return None
