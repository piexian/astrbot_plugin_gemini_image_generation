"""处理切图命令的网格参数、源图和合并转发。"""

from __future__ import annotations

import asyncio
import re
import time
from typing import TYPE_CHECKING

from astrbot.api import logger
from astrbot.api.message_components import Image, Node, Plain

from ..background_notify import _event_stopped
from ..core.errors import redact_text
from ..image_splitter import resolve_split_source_to_path, split_image
from .routing import command_prompt

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent

MAX_MANUAL_SLICES = 25


def _grid_text(event: AstrMessageEvent, grid: str | int | None) -> str:
    """先从正文和原消息还原网格，最后才用宿主传入的首个参数。"""
    raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
    if isinstance(raw, dict):
        raw = raw.get("raw_message") or raw.get("message")
    if isinstance(raw, list):
        raw = " ".join(
            str(part["data"].get("text") or "")
            for part in raw
            if isinstance(part, dict)
            and isinstance(part.get("data"), dict)
            and part.get("type") == "text"
        )

    text = command_prompt(event.message_str, "", "切图")
    for value in (text, raw, grid):
        if not isinstance(value, (str, int)):
            continue
        cleaned = re.sub(r"\[CQ:[^\]]+\]", " ", str(value)).replace("[图片]", " ")
        args = cleaned.split("切图", 1)[-1].strip()
        if args and not re.fullmatch(r"\d", args):
            return args
    return ""


def _parse_manual_grid(text: str) -> tuple[int | None, int | None]:
    """按列、行顺序识别分隔符写法或两位紧凑写法。"""
    match = (
        re.match(r"^(\d+)\s*[xX*]\s*(\d+)", text)
        or re.match(r"^(\d+)\s+(\d+)", text)
        or re.fullmatch(r"(\d)(\d)", text)
    )
    if match:
        cols, rows = map(int, match.groups())
        if cols and rows:
            return cols, rows
    return None, None


async def split_image_command(plugin, event: AstrMessageEvent, grid: str | int | None):
    """切割消息中的第一张图片，手动网格和吸附模式跳过视觉识别。"""
    if not plugin.rate_limiter.allows_group(event):
        return

    text = _grid_text(event, grid)
    try:
        manual_cols, manual_rows = _parse_manual_grid(text)
    except ValueError:
        yield event.plain_result("网格数字过长，请重新指定列数和行数。")
        return
    if manual_cols and manual_rows and manual_cols * manual_rows > MAX_MANUAL_SLICES:
        yield event.plain_result(
            f"手动切图最多 {MAX_MANUAL_SLICES} 张，请调整网格大小。"
        )
        return

    use_sticker_cutter = "吸附" in text
    if use_sticker_cutter:
        logger.info("检测到吸附关键词，优先使用自适应贴纸切分")

    images, _ = await plugin.image_handler.fetch_images_from_event(
        event, include_at_avatars=False
    )
    if not images:
        yield event.plain_result("❌ 未找到可切割的图片。")
        return

    path = await resolve_split_source_to_path(
        images[0],
        image_input_mode="force_base64",
        api_client=plugin.api_client,
        download_qq_image_fn=plugin.image_handler.download_qq_image,
    )
    if not path:
        logger.warning(
            f"[切图] 源图解析为空: umo={getattr(event, 'unified_msg_origin', None)}"
        )
        yield event.plain_result("❌ 图片下载/解析失败，无法进行切割。")
        return

    ai_rows = ai_cols = None
    if not manual_cols and not use_sticker_cutter and plugin.cfg.vision_provider_id:
        detected = await plugin.vision_handler.detect_grid_rows_cols(path)
        if _event_stopped(event):
            return
        if detected:
            ai_rows, ai_cols = detected

    if manual_cols and manual_rows:
        message = f"✂️ 按 {manual_cols}x{manual_rows} 网格切割图片..."
    elif ai_rows and ai_cols:
        message = f"🤖 AI 识别到 {ai_cols}x{ai_rows} 网格，优先切割..."
    elif use_sticker_cutter:
        message = "✂️ 使用自适应贴纸切分算法切图..."
    else:
        message = "✂️ 正在使用自适应贴纸切分算法..."
    yield event.plain_result(message)

    start = time.perf_counter()
    try:
        files = await asyncio.to_thread(
            split_image,
            path,
            rows=6,
            cols=4,
            manual_rows=manual_rows,
            manual_cols=manual_cols,
            use_sticker_cutter=use_sticker_cutter,
            ai_rows=ai_rows,
            ai_cols=ai_cols,
        )
    except Exception as exc:
        logger.error(f"切割图片时发生异常: {redact_text(exc)[:240]}")
        files = []
    if _event_stopped(event):
        return
    if not files:
        yield event.plain_result("❌ 图片切割失败，未生成有效切片。")
        return

    yield event.plain_result(f"⏱️ 切割耗时 {time.perf_counter() - start:.1f}s")
    yield _forward_slices(event, files)


def _forward_slices(event: AstrMessageEvent, files: list[str]):
    """按切片顺序构造合并转发消息，保留无法加载的切片位置。"""
    content = [Plain("切片：")]
    for path in files:
        try:
            content.append(Image.fromFileSystem(path))
        except Exception:
            content.append(Plain(f"[切片发送失败]: {path}"))

    sender_id = getattr(getattr(event, "message_obj", None), "self_id", "0") or "0"
    node = Node(uin=sender_id, name="Gemini切图", content=content)
    return event.chain_result([node])
