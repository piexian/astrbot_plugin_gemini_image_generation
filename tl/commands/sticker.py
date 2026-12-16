"""处理表情包命令的生成、切片和发送。"""

from __future__ import annotations

import asyncio
import time
from contextlib import aclosing
from pathlib import Path
from typing import TYPE_CHECKING

from astrbot.api import logger

from ..background_notify import ForegroundStopped, _event_stopped, cancel_unsettled_job
from ..core.errors import redact_text
from ..format_error import format_error_message
from ..prompt_templates import render_template
from ..split_limits import (
    InvalidSplitImage,
    SplitLimitError,
    run_split_worker,
    split_slot,
)
from ..split_source import resolve_split_source_to_path
from .generation import no_reference_message
from .quick import quick_dimensions, quick_template
from .routing import command_prompt, parse_generation_route

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent


async def quick_sticker(plugin, event: AstrMessageEvent, prompt: str):
    """按模板要求校验参考图，分流整图和切片任务。"""
    if not plugin.rate_limiter.allows_group(event):
        return
    prompt = command_prompt(event.message_str, prompt, "快速", "表情包")
    prompt, requested_provider, requested_model = parse_generation_route(
        prompt, plugin.cfg.provider_candidates
    )
    yield event.plain_result("🎨 使用表情包模式生成图像...")

    use_avatar = await plugin.avatar_handler.should_use_avatar(event)
    images, avatars = await plugin.image_handler.fetch_images_from_event(
        event, include_at_avatars=use_avatar
    )
    images = plugin.image_handler.filter_valid_reference_images(
        images, source="消息图片"
    )
    avatars = plugin.image_handler.filter_valid_reference_images(avatars, source="头像")

    simple_mode = prompt.startswith("简单")
    user_prompt = prompt.removeprefix("简单").strip()
    template = quick_template(plugin, "sticker-simple" if simple_mode else "sticker")
    if template.reference == "required" and not images and not avatars:
        yield event.plain_result(
            no_reference_message(
                "表情包",
                "请附上一张清晰的角色参考图（如头像或原表情）后再试。",
            )
        )
        return

    resolution, aspect_ratio = quick_dimensions(plugin, template, "sticker")
    full_prompt = render_template(
        template,
        user_prompt,
        rows=plugin.cfg.sticker_grid_rows,
        cols=plugin.cfg.sticker_grid_cols,
    )

    if not plugin.cfg.enable_sticker_split:
        async with aclosing(
            plugin._quick_generate_image(
                event,
                full_prompt,
                use_avatar,
                keyword_match_text=prompt,
                override_resolution=resolution,
                override_aspect_ratio=aspect_ratio,
                requested_provider=requested_provider,
                requested_model=requested_model,
                template_id=template.id,
                prefetched_references=(images, avatars),
            )
        ) as results:
            async for result in results:
                yield result
        return

    v2_service = plugin._ensure_v2_service()
    if v2_service is None:
        yield event.plain_result("❌ 生成服务尚未初始化")
        return
    keyword_paths = plugin.image_generator.keyword_reference_paths(
        prompt, len(images) + len(avatars)
    )
    allowed, limit_message = await plugin._check_command_generation_limit(
        event,
        requested_provider=requested_provider,
        requested_model=requested_model,
        has_reference_images=bool(images or avatars or keyword_paths),
    )
    if not allowed:
        if limit_message:
            yield event.plain_result(limit_message)
        return

    api_start_time = time.perf_counter()
    try:
        # 提交时检查额度和队列，只有准入成功后才能提示正在生成。
        submission = await plugin.image_generator.submit_v2(
            event=event,
            v2_service=v2_service,
            prompt=full_prompt,
            keyword_match_text=prompt,
            reference_images=images,
            avatar_reference=avatars,
            override_resolution=resolution,
            override_aspect_ratio=aspect_ratio,
            requested_provider=requested_provider,
            requested_model=requested_model,
            admission={"event": event},
            quota={"cost": 1},
            template_id=template.id,
        )
        if submission.handle is None:
            if not submission.silent:
                yield event.plain_result(submission.message)
            return

        try:
            yield event.plain_result("🎨  生成中...")
        except (asyncio.CancelledError, GeneratorExit):
            # 进度提示发出时任务已经提交，只取消尚未出图的任务。
            await cancel_unsettled_job(v2_service, submission.handle.job_id)
            raise

        try:
            success, result_data = await plugin.image_generator.wait_v2(
                v2_service=v2_service,
                handle=submission.handle,
                requested_provider=requested_provider,
                requested_model=requested_model,
                event=event,
            )
        except ForegroundStopped:
            return
        if _event_stopped(event):
            return
        api_duration = time.perf_counter() - api_start_time

        if not success or not isinstance(result_data, tuple):
            if isinstance(result_data, str):
                yield event.plain_result(result_data)
            else:
                yield event.plain_result(
                    "❌ 表情包生成未成功。\n"
                    "🧐 可能原因：模型未返回有效结果或参考图处理失败。\n"
                    "✅ 建议：重新上传参考图或稍后再试。"
                )
            return

        image_urls, image_paths, _, _ = result_data
        source = next((p for p in image_paths if p and Path(p).exists()), None)
        if not source and image_urls:
            source = image_urls[0]
        if not source:
            yield event.plain_result(
                "❌ 未获取到可用的表情源图。\n"
                "🧐 可能原因：模型未返回图像或图像保存失败。\n"
                "✅ 建议：检查日志后重试，或更换模型/提示词。"
            )
            return

        async with aclosing(
            _split_and_send(plugin, event, source, api_duration)
        ) as results:
            async for result in results:
                yield result
    except Exception as e:
        logger.error(f"表情包生成失败: {redact_text(str(e))[:240]}", exc_info=True)
        yield event.plain_result(format_error_message(e))


async def _split_and_send(
    plugin, event: AstrMessageEvent, source: str, api_duration: float
):
    """超限时保留生成结果，跳过切片并回发整图。"""
    try:
        async with (
            split_slot(),
            aclosing(_process_sheet(plugin, event, source, api_duration)) as results,
        ):
            async for result in results:
                yield result
    except InvalidSplitImage as exc:
        if not _event_stopped(event):
            yield event.plain_result(str(exc))
    except SplitLimitError as exc:
        if not _event_stopped(event):
            yield event.plain_result(f"{exc} 已跳过切图，保留原图。")
            if not _event_stopped(event):
                yield event.image_result(source)


async def _process_sheet(
    plugin, event: AstrMessageEvent, source: str, api_duration: float
):
    """切片失败时回发原图，成功时报告耗时并发送切片。"""
    path = await resolve_split_source_to_path(source, api_client=plugin.api_client)
    if not path:
        if _event_stopped(event):
            return
        yield event.plain_result("❌ 表情源图为远程链接，但下载到本地失败，无法切割。")
        async for result in plugin.message_sender.safe_send(
            event, event.image_result(source)
        ):
            yield result
        return

    grid = None
    if plugin.cfg.vision_provider_id:
        grid = await plugin.vision_handler.detect_grid_rows_cols(path)
    if _event_stopped(event):
        return
    yield event.plain_result("✂️ 正在切割图片...")
    if _event_stopped(event):
        return
    start = time.perf_counter()
    files = await _split_stickers(plugin, path, grid)
    split_duration = time.perf_counter() - start
    if _event_stopped(event):
        return
    if not files:
        yield event.plain_result("❌ 图片切割失败，无法生成表情包切片。")
        async for result in plugin.message_sender.safe_send(
            event, event.image_result(path)
        ):
            yield result
        return

    stats = plugin.image_generator.get_request_stats()
    yield event.plain_result(_format_stats(stats, api_duration, split_duration))
    error = await plugin.message_sender.send_slices(event, files, preview_path=path)
    if error:
        yield event.plain_result(error)


async def _split_stickers(plugin, path: str, grid: tuple[int, int] | None) -> list[str]:
    """视觉裁剪没有返回切片时，在线程中执行本地切图。"""
    from ..image_splitter import split_image

    try:
        if plugin.cfg.enable_llm_crop:
            files = await plugin.vision_handler.llm_detect_and_split(path)
            if files:
                return files
        rows, cols = grid or (None, None)
        return await run_split_worker(
            split_image,
            path,
            rows=6,
            cols=4,
            use_sticker_cutter=True,
            ai_rows=rows,
            ai_cols=cols,
        )
    except SplitLimitError:
        raise
    except Exception as exc:
        logger.error(f"切割图片时发生异常: {redact_text(exc)[:240]}")
        return []


def _format_stats(
    stats: dict[str, object], api_duration: float, split_duration: float
) -> str:
    parts = [f"⏱️ API耗时 {api_duration:.1f}s", f"切割耗时 {split_duration:.1f}s"]
    provider = stats.get("successful_provider")
    model = stats.get("successful_model")
    alias = stats.get("successful_model_alias")
    if provider:
        parts.append(f"供应商 {provider}")
    if model:
        model_text = f"{alias}（{model}）" if alias else str(model)
        parts.append(f"模型 {model_text}")
    return " | ".join(parts)
