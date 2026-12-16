"""切图入口和裁剪算法共用的资源上限。"""

from __future__ import annotations

import asyncio
import struct
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path

from astrbot.api import logger
from PIL import Image

from .core.errors import redact_text
from .reference_image import detect_reference_image_mime

MAX_SOURCE_BYTES = 16 * 1024 * 1024
MAX_AUTO_PIXELS = 2048 * 2048
MAX_AUTO_EDGE = 4096
MAX_MANUAL_PIXELS = 4096 * 4096
MAX_MANUAL_SLICES = 25
MAX_AUTO_SLICES = 36
_ANIMATED_IMAGE = "不支持切分动图，请发送静态图片。"


class SplitLimitError(ValueError):
    """拒绝继续取图或切分，禁止改用其他算法重试。"""


class InvalidSplitImage(SplitLimitError):
    """源文件无法识别，不能作为图片回发。"""

    def __init__(
        self, message: str = "未能识别图片内容，文件可能已损坏或不完整，请重新发送。"
    ):
        super().__init__(message)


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


def _source_format(data: bytes) -> str | None:
    """按文件内容判定切图格式，不信任扩展名和消息声明的 MIME。"""
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "GIF"
    if data.startswith(b"BM"):
        return "BMP"
    if data.startswith((b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+")):
        return "TIFF"
    if data[4:12] in (b"ftypavif", b"ftypavis"):
        return "AVIF"
    mime = detect_reference_image_mime(data)
    return mime.removeprefix("image/").upper() if mime else None


def _check_webp_header(data: bytes, *, manual: bool) -> None:
    """在 Pillow 创建 WebP 解码器并分配画布前检查动画标记和尺寸。"""
    chunk = data[12:16]
    if chunk == b"VP8X" and len(data) >= 30:
        if data[20] & 0x02:
            raise SplitLimitError(_ANIMATED_IMAGE)
        width = int.from_bytes(data[24:27], "little") + 1
        height = int.from_bytes(data[27:30], "little") + 1
    elif chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
        bits = int.from_bytes(data[21:25], "little")
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
    elif chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
        width = int.from_bytes(data[26:28], "little") & 0x3FFF
        height = int.from_bytes(data[28:30], "little") & 0x3FFF
    else:
        raise InvalidSplitImage()
    check_dimensions(width, height, manual=manual)


def _check_gif_trailer(data: bytes, offset: int) -> None:
    """从首帧压缩数据开始按子块长度查找 GIF 结束标记，忽略标记后的附加数据。"""
    while offset < len(data):
        size = data[offset]
        offset += 1 + size
        if size:
            continue
        if data.startswith(b";", offset):
            return
        if not data.startswith(b"!", offset):
            break
        # 图像和结束标记之间还可包含注释等扩展块。
        offset += 2
    raise InvalidSplitImage()


def check_header(data: bytes, *, manual: bool, partial: bool = False) -> None:
    """先检查静态格式和尺寸，远程前缀不完整时等收齐后再判定。"""
    check_bytes(len(data))
    if partial and len(data) < 30:
        return
    if not data:
        raise InvalidSplitImage()
    image_format = _source_format(data)
    if not image_format:
        raise InvalidSplitImage(
            "未知图片格式，请发送 JPEG、PNG、WebP 或单帧 GIF 图片。"
        )
    if image_format not in {"JPEG", "PNG", "WEBP", "GIF"}:
        raise SplitLimitError(f"切图不支持 {image_format} 格式，请转换为 JPEG 或 PNG。")
    if image_format == "WEBP":
        _check_webp_header(data, manual=manual)
        if partial:
            return

    try:
        with Image.open(BytesIO(data), formats=(image_format,)) as image:
            check_dimensions(*image.size, manual=manual)
            if getattr(image, "is_animated", False):
                raise SplitLimitError(_ANIMATED_IMAGE)
            if image.format != image_format:
                raise InvalidSplitImage()
            if partial:
                return
            if image_format == "GIF":
                _check_gif_trailer(data, image.tile[0][2])
            elif image_format == "JPEG" and not data.endswith(b"\xff\xd9"):
                # 附加数据可能跟在结束标记后，由解码器区分完整图像和截断的扫描流。
                image.load()
            else:
                image.verify()
    except SplitLimitError:
        raise
    except Image.DecompressionBombError as exc:
        raise SplitLimitError("图片像素过多，请缩小图片后重试。") from exc
    except (
        OSError,
        ValueError,
        SyntaxError,
        EOFError,
        IndexError,
        struct.error,
    ) as exc:
        if partial:
            return
        raise InvalidSplitImage() from exc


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
