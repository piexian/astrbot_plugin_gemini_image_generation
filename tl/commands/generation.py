"""处理生图、改图与换风格命令。"""

from __future__ import annotations

import asyncio
import time
from contextlib import aclosing
from typing import TYPE_CHECKING

from astrbot.api import logger

from ..background_notify import ForegroundStopped, _event_stopped, cancel_unsettled_job
from ..core.errors import redact_text
from ..enhanced_prompts import (
    get_generation_prompt,
    get_modification_prompt,
    get_style_change_prompt,
)
from .routing import command_prompt, parse_generation_route, split_args

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent


def no_reference_message(mode: str, suggestion: str) -> str:
    """构建缺少参考图的统一提示"""
    return (
        f"❌ {mode}模式需要参考图。\n"
        "🧐 可能原因：消息中未附带图片，或图片格式/大小不被支持。\n"
        f"✅ 建议：{suggestion}"
    )


async def generate_image(plugin, event: AstrMessageEvent, prompt: str):
    if not plugin.rate_limiter.allows_group(event):
        return
    prompt = command_prompt(event.message_str, prompt, "生图")
    prompt, requested_provider, requested_model = parse_generation_route(
        prompt, plugin.cfg.provider_candidates
    )
    if not prompt.strip():
        yield event.plain_result("❌ 图像描述不能为空")
        return
    use_avatar = await plugin.avatar_handler.should_use_avatar(event)
    generation_prompt = get_generation_prompt(prompt)

    yield event.plain_result("🎨 开始生成图像...")

    async with aclosing(
        plugin._quick_generate_image(
            event,
            generation_prompt,
            use_avatar,
            keyword_match_text=prompt,
            requested_provider=requested_provider,
            requested_model=requested_model,
        )
    ) as results:
        async for result in results:
            yield result


async def modify_image(plugin, event: AstrMessageEvent, prompt: str):
    if not plugin.rate_limiter.allows_group(event):
        return
    prompt = command_prompt(event.message_str, prompt, "改图")
    prompt, requested_provider, requested_model = parse_generation_route(
        prompt, plugin.cfg.provider_candidates
    )
    if not prompt.strip():
        yield event.plain_result("❌ 修改描述不能为空")
        return
    modification_prompt = get_modification_prompt(prompt)

    yield event.plain_result("🎨 开始修改图像...")

    use_avatar = await plugin.avatar_handler.should_use_avatar(event)

    async with aclosing(
        plugin._quick_generate_image(
            event,
            modification_prompt,
            use_avatar,
            keyword_match_text=prompt,
            is_modification=True,
            requested_provider=requested_provider,
            requested_model=requested_model,
        )
    ) as results:
        async for result in results:
            yield result


async def change_style(plugin, event: AstrMessageEvent, style: str, prompt: str):
    if not plugin.rate_limiter.allows_group(event):
        return
    tail = command_prompt(event.message_str, "", "换风格")
    tail, requested_provider, requested_model = parse_generation_route(
        tail, plugin.cfg.provider_candidates
    )
    tail_tokens = split_args(tail)
    if tail_tokens:
        style = tail_tokens[0]
        prompt = " ".join(tail_tokens[1:]).strip()

    if not str(style or "").strip():
        yield event.plain_result("❌ 风格不能为空")
        return
    full_prompt = get_style_change_prompt(style, prompt)

    combined_prompt = f"{style} {prompt}".strip()
    use_avatar = await plugin.avatar_handler.should_use_avatar_for_prompt(
        event, combined_prompt
    )
    (
        reference_images,
        avatar_reference,
    ) = await plugin.image_handler.fetch_images_from_event(
        event, include_at_avatars=use_avatar
    )

    reference_images = plugin.image_handler.filter_valid_reference_images(
        reference_images, source="消息图片"
    )
    avatar_reference = plugin.image_handler.filter_valid_reference_images(
        avatar_reference, source="头像"
    )
    if not reference_images and not avatar_reference:
        yield event.plain_result(
            no_reference_message(
                "换风格",
                "请附上一张参考图片后再使用 /换风格 指令。",
            )
        )
        return

    v2_service = plugin._ensure_v2_service()
    if v2_service is None:
        yield event.plain_result("❌ 生成服务尚未初始化")
        return
    allowed, limit_message = await plugin._check_command_generation_limit(
        event,
        requested_provider=requested_provider,
        requested_model=requested_model,
        has_reference_images=True,
    )
    if not allowed:
        if limit_message:
            yield event.plain_result(limit_message)
        return

    # 额度与队列准入在 submit 内完成，拒绝提示必须先于"开始转换风格"发出。
    submission = await plugin.image_generator.submit_v2(
        event=event,
        v2_service=v2_service,
        prompt=full_prompt,
        keyword_match_text=combined_prompt,
        reference_images=reference_images,
        avatar_reference=avatar_reference,
        requested_provider=requested_provider,
        requested_model=requested_model,
        admission={"event": event},
        quota={"cost": 1},
    )
    if submission.handle is None:
        if not submission.silent:
            yield event.plain_result(submission.message)
        return

    try:
        yield event.plain_result("🎨 开始转换风格...")
    except (asyncio.CancelledError, GeneratorExit):
        # Job 已在上面提交：未落地则取消生成，已落地则保留记录。
        await cancel_unsettled_job(v2_service, submission.handle.job_id)
        raise

    api_start = time.perf_counter()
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
    api_duration = time.perf_counter() - api_start

    send_start = time.perf_counter()
    if success and result_data:
        image_urls, image_paths, text_content, thought_signature = result_data
        try:
            await plugin.message_sender.send_results_with_stream_retry(
                event=event,
                image_urls=image_urls,
                image_paths=image_paths,
                text_content=text_content,
                thought_signature=thought_signature,
                scene="换风格",
            )
        except Exception as e:
            logger.warning(f"换风格结果发送失败: {redact_text(str(e))[:240]}")
            yield event.plain_result("⚠️ 图像已生成，但发送失败，请查看日志。")
    else:
        yield event.plain_result(result_data)
    send_duration = time.perf_counter() - send_start
    if _event_stopped(event):
        return

    request_stats = plugin.image_generator.get_request_stats()
    async for res in plugin.message_sender.send_api_duration(
        event,
        api_duration,
        send_duration,
        retry_count=request_stats.get("retry_count", 0),
        retry_note=request_stats.get("retry_note"),
        token_usage=request_stats.get("token_usage"),
        provider=request_stats.get("successful_provider"),
        model=request_stats.get("successful_model"),
        model_alias=request_stats.get("successful_model_alias"),
    ):
        yield res
