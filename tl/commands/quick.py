"""处理快速命令的模板选择、尺寸覆盖和生成参数。"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import aclosing
from functools import partial
from typing import TYPE_CHECKING

from astrbot.api import logger

from ..prompt_templates import PromptTemplate, builtin_template, render_template
from ..provider_runtime import provider_operation
from .generation import no_reference_message
from .routing import command_prompt, parse_generation_route, split_args

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent


def quick_template(plugin, template_id: str) -> PromptTemplate:
    store = getattr(plugin, "prompt_templates", None)
    if store is not None:
        try:
            found = store.get(template_id)
            if found is not None:
                return found
        except Exception as exc:
            logger.warning("[模板库] 读取模板失败，改用内置定义: %s", exc)
    return builtin_template(template_id)


def quick_dimensions(
    plugin, template: PromptTemplate, mode_key: str
) -> tuple[str, str]:
    """按字段依次应用内置默认值、快捷模式配置和工作台模板覆盖。"""
    defaults = builtin_template(template.id).defaults
    resolution, aspect_ratio = plugin.cfg.quick_mode_overrides.get(mode_key) or (
        None,
        None,
    )
    store = getattr(plugin, "prompt_templates", None)
    override = store.builtin_override(template.id) if store is not None else {}
    custom = override.get("defaults")
    if not isinstance(custom, dict):
        custom = {}
    return (
        str(custom.get("resolution") or resolution or defaults.get("resolution") or ""),
        str(
            custom.get("aspect_ratio")
            or aspect_ratio
            or defaults.get("aspect_ratio")
            or ""
        ),
    )


def template_mode(
    plugin, event: AstrMessageEvent, prompt: str, mode_name: str, mode_key: str
):
    """普通快捷模式在识别模型选择器后再渲染模板。"""
    prompt = command_prompt(event.message_str, prompt, "快速", mode_name)
    template = quick_template(plugin, mode_key)
    resolution, aspect_ratio = quick_dimensions(plugin, template, mode_key)
    return handle_quick_mode(
        plugin,
        event,
        prompt,
        resolution,
        aspect_ratio,
        mode_name,
        template_id=template.id,
        render_prompt=partial(render_template, template),
    )


def figure_mode(plugin, event: AstrMessageEvent, prompt: str):
    """手办化先解析路由和风格，再用渲染后的提示词匹配头像与关键词。"""
    prompt = command_prompt(event.message_str, prompt, "快速", "手办化")
    prompt, provider, model = parse_generation_route(
        prompt, plugin.cfg.provider_candidates
    )
    tokens = split_args(prompt)
    style = tokens[0].rstrip(",，").lower() if tokens else ""
    if style in ("1", "pvc", "2", "gk"):
        tokens = tokens[1:]
    template_id = "figure-gk" if style in ("2", "gk") else "figure-pvc"
    template = quick_template(plugin, template_id)
    resolution, aspect_ratio = quick_dimensions(plugin, template, "figure")
    return handle_quick_mode(
        plugin,
        event,
        render_template(template, " ".join(tokens).strip()),
        resolution,
        aspect_ratio,
        "手办化",
        template_id=template.id,
        requested_provider=provider,
        requested_model=model,
        parse_route=False,
        require_reference_images=True,
        no_reference_hint=(
            "请附上一张参考图片，或引用一张图片后再使用 /快速 手办化；"
            "手办化属于改图模式，需要参考图。"
        ),
    )


def _is_no_reference_rejection(
    result: object, *, mode: str, suggestion: str | None
) -> bool:
    """识别快捷改图流程返回的缺少参考图结果。"""
    if getattr(result, "_no_reference_rejection", False):
        return True
    if not isinstance(result, str):
        return False
    return result == no_reference_message(
        mode,
        suggestion or "请附上一张参考图片后再使用 /改图 指令。",
    )


@provider_operation("command")
async def handle_quick_mode(
    plugin,
    event: AstrMessageEvent,
    prompt: str,
    resolution: str,
    aspect_ratio: str,
    mode_name: str,
    *,
    template_id: str | None = None,
    render_prompt: Callable[[str], str] | None = None,
    requested_provider: str | None = None,
    requested_model: str | None = None,
    parse_route: bool = True,
    is_modification: bool = False,
    no_reference_hint: str | None = None,
    require_reference_images: bool = False,
):
    """在配置租约内检查群权限、选择候选并转交生成。"""
    if not plugin.rate_limiter.allows_group(event):
        return
    if parse_route and requested_provider is None and requested_model is None:
        prompt, requested_provider, requested_model = parse_generation_route(
            prompt, plugin.cfg.provider_candidates
        )

    special_reference_mode = require_reference_images or is_modification
    if not special_reference_mode:
        yield event.plain_result(f"🎨 使用{mode_name}模式生成图像...")
    full_prompt = render_prompt(prompt) if render_prompt else prompt
    use_avatar = await plugin.avatar_handler.should_use_avatar_for_prompt(event, prompt)

    generation_kwargs = {
        "keyword_match_text": prompt,
        "override_resolution": resolution,
        "override_aspect_ratio": aspect_ratio,
        "requested_provider": requested_provider,
        "requested_model": requested_model,
        "template_id": template_id,
        "is_modification": is_modification,
        "no_reference_hint": no_reference_hint,
    }
    if require_reference_images:
        generation_kwargs["require_reference_images"] = True

    async with aclosing(
        plugin._quick_generate_image(
            event,
            full_prompt,
            use_avatar,
            **generation_kwargs,
        )
    ) as results:
        if not special_reference_mode:
            async for result in results:
                yield result
            return

        first = await anext(results, None)
        if first is not None and _is_no_reference_rejection(
            first,
            mode="手办化" if require_reference_images else "改图",
            suggestion=no_reference_hint,
        ):
            yield first
            return

        yield event.plain_result(f"🎨 使用{mode_name}模式生成图像...")
        if first is not None:
            yield first
        async for result in results:
            yield result


def _keyword_bindings_listing(plugin) -> str:
    """列出启用的关键词绑定；/快速 关键词 无参时展示。"""
    bindings = plugin.keyword_trigger.enabled_bindings()
    if not bindings:
        return "还没有启用的关键词绑定；请在 Studio 关键词页签添加。"
    lines = ["已配置的关键词绑定："]
    for binding in bindings:
        labels = []
        for ref_id in binding.ref_ids:
            resolved = plugin._resolve_keyword_ref(ref_id)
            labels.append(resolved["label"] if resolved else f"{ref_id}（缺失）")
        for rel in binding.ref_files:
            resolved = plugin._resolve_keyword_file(rel)
            name = rel.rsplit("/", 1)[-1]
            labels.append(resolved["label"] if resolved else f"{name}（缺失）")
        for address in binding.ref_addresses:
            resolved = plugin.keyword_media.resolve_address(address)
            labels.append(address if resolved else f"{address}（缺失）")
        targets = "、".join(labels) if labels else "无参考图"
        fragment = binding.prompt_append or "无提示词片段"
        lines.append(
            f"- {binding.name}：触发词 [{'、'.join(binding.words)}] → {targets}；{fragment}"
        )
    return "\n".join(lines)


@provider_operation("command")
async def keyword_mode(plugin, event: AstrMessageEvent, prompt: str):
    """按原始命令文本显式匹配关键词绑定。"""
    if not plugin.rate_limiter.allows_group(event):
        return
    prompt = command_prompt(event.message_str, prompt, "快速", "关键词")
    keyword_trigger = getattr(plugin, "keyword_trigger", None)
    if keyword_trigger is None or not keyword_trigger.enabled_bindings():
        yield event.plain_result("还没有可用的关键词绑定；请在 Studio 关键词页签添加。")
        return
    if keyword_trigger.mode != "command":
        yield event.plain_result(
            "当前为自动匹配模式，生成文本会自动注入关键词绑定，无需此子指令。"
        )
        return
    if not prompt.strip():
        yield event.plain_result(_keyword_bindings_listing(plugin))
        return
    use_avatar = await plugin.avatar_handler.should_use_avatar(event)
    # 手动图与头像先占位，生成入口再按剩余槽位展开关键词。
    async with aclosing(
        plugin._quick_generate_image(
            event,
            prompt,
            use_avatar,
            keyword_explicit_text=prompt,
        )
    ) as results:
        async for result in results:
            yield result
