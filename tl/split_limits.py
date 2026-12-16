"""切图入口和裁剪算法共用的资源上限。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path

from astrbot.api import logger
from PIL import Image

from .core.errors import redact_text

MAX_SOURCE_BYTES = 16 * 1024 * 1024
MAX_AUTO_PIXELS = 2048 * 2048
MAX_AUTO_EDGE = 4096
MAX_MANUAL_PIXELS = 4096 * 4096
MAX_MANUAL_SLICES = 25
MAX_AUTO_SLICES = 36


class SplitLimitError(ValueError):
    """拒绝继续取图或切分，禁止改用其他算法重试。"""


_slot = asyncio.Lock()
_unfinished: set[asyncio.Task] = set()


@asynccontextmanager
async def split_slot():
    """切图和已生成的表情包共享一个名额，不排队持有图片。"""
    if _slot.locked() or _unfinished:
        raise SplitLimitError("正在处理其他切图任务，请稍后再试。")
    async with _slot:
        yield


def _worker_finished(task: asyncio.Task) -> None:
    _unfinished.discard(task)
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.warning(f"取消后的切图任务失败: {redact_text(error)[:240]}")


async def run_split_worker(func, *args, **kwargs):
    """命令取消后，线程实际退出前仍阻止下一个切图任务进入。"""
    task = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        _unfinished.add(task)
        task.add_done_callback(_worker_finished)
        raise


def check_bytes(size: int) -> None:
    if size > MAX_SOURCE_BYTES:
        raise SplitLimitError("切图文件不能超过 16 MiB，请缩小图片后重试。")


def check_dimensions(width: int, height: int, *, manual: bool = False) -> None:
    pixels = width * height
    if pixels <= 0:
        raise SplitLimitError("无法确定图片尺寸，已停止切图。")
    if pixels > MAX_MANUAL_PIXELS:
        raise SplitLimitError("图片过大，切图最多支持 16,777,216 像素，请缩小图片。")
    if not manual and (pixels > MAX_AUTO_PIXELS or max(width, height) > MAX_AUTO_EDGE):
        raise SplitLimitError(
            "图片过大，自动切图最多支持 4,194,304 像素，最长边 4096 像素。"
            "请缩小图片或手动指定网格。"
        )


def check_slice_count(count: int, *, manual: bool = False) -> None:
    if manual and count > MAX_MANUAL_SLICES:
        raise SplitLimitError("手动切图最多 25 张，请调整网格大小。")
    if count > MAX_AUTO_SLICES:
        raise SplitLimitError("自动切图最多 36 张，请调整网格大小。")


def check_header(data: bytes, *, manual: bool, partial: bool = False) -> None:
    """只读文件头，远程前缀不完整时等收齐后再判定。"""
    check_bytes(len(data))
    try:
        with Image.open(BytesIO(data)) as image:
            width, height = image.size
    except Image.DecompressionBombError as exc:
        raise SplitLimitError("图片像素过多，请缩小图片后重试。") from exc
    except (OSError, ValueError, SyntaxError) as exc:
        if partial:
            return
        raise SplitLimitError("无法确定图片尺寸，已停止切图。") from exc
    check_dimensions(width, height, manual=manual)


def read_split_image(path: str, *, manual: bool = False) -> bytes:
    """读取有大小上限的快照，保证解码和尺寸检查针对同一份数据。"""
    source = Path(path)
    if not source.is_file():
        raise SplitLimitError("未找到可切割的图片文件。")
    check_bytes(source.stat().st_size)
    with source.open("rb") as stream:
        data = stream.read(MAX_SOURCE_BYTES + 1)
    check_header(data, manual=manual)
    return data
