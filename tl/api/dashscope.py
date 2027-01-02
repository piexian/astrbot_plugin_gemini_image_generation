"""DashScope（阿里云百炼）图像生成供应商实现。

接入 multimodal-generation 同步接口，支持 wan2.7、qwen-image-2.0/2.1/3.0/3.5 系列与 z-image-turbo。
端点、参数门控与尺寸规则详见 docs/config.md 的 dashscope_settings 章节。
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

import aiohttp
from astrbot.api import logger

from ..api_types import APIError, ApiRequestConfig
from .base import ProviderRequest
from .provider_limits import (
    MAX_REFERENCE_IMAGES_DASHSCOPE,
    MAX_REFERENCE_IMAGES_DASHSCOPE_QWEN3,
    MAX_REFERENCE_IMAGES_DASHSCOPE_QWEN35,
)
from .reference_values import resolve_reference_api_values
from .size_utils import size_from_budget

# 官方默认 API Base
_DEFAULT_API_BASE: str = "https://maas.qianwenaiapi.com"

# Token Plan 套餐端点
_TOKEN_PLAN_API_BASE: str = "https://token-plan.cn-beijing.maas.aliyuncs.com"

# endpoint_mode → 默认 API Base
_ENDPOINT_BASES: dict[str, str] = {
    "dashscope": _DEFAULT_API_BASE,
    "token_plan": _TOKEN_PLAN_API_BASE,
}

# 同步调用端点路径
_SYNC_ENDPOINT_PATH: str = "/api/v1/services/aigc/multimodal-generation/generation"

# 默认模型
_DEFAULT_MODEL: str = "wan2.7-image-pro"

# wan2.7 专用简写尺寸
_SHORTHAND_SIZES: frozenset[str] = frozenset({"1K", "2K", "4K"})

# 各模型分辨率档位上限：官方仅 wan2.7-image-pro 文生图支持 4K，其余一律 2K 封顶
_MAX_TIER_BY_MODEL_DEFAULT: str = "2K"
_MAX_TIER_WAN27_PRO: str = "4K"

# 官方 Qwen-Image 3.5 / 3.0 / 2.1 尺寸像素面积范围（512² 至 2048²），宽高比 1:8~8:1
_QWEN_VERIFIED_SIZE_PREFIXES: tuple[str, ...] = (
    "qwen-image-3.5",
    "qwen-image-3.0",
    "qwen-image-2.1",
)
_QWEN_MIN_AREA: int = 512 * 512
_QWEN_MAX_AREA: int = 2048 * 2048


def _max_tier_for(
    model: str, *, has_reference: bool = False, sequential: bool = False
) -> str:
    name = (model or "").strip().lower()
    # 4K 仅 wan2.7-image-pro 文生图且非顺序模式支持；编辑或顺序模式 2K 封顶
    if not has_reference and not sequential and name.startswith("wan2.7-image-pro"):
        return _MAX_TIER_WAN27_PRO
    return _MAX_TIER_BY_MODEL_DEFAULT


# WxH / W×H / W*H 尺寸格式
_SIZE_RE = re.compile(r"^(\d{2,5})\s*[x×*]\s*(\d{2,5})$")

# 官方推荐分辨率表
_SIZE_TABLE: dict[tuple[str, str], str] = {
    ("4K", "1:1"): "4096*4096",
    ("4K", "16:9"): "4096*2304",
    ("4K", "9:16"): "2304*4096",
    ("4K", "4:3"): "4096*3072",
    ("4K", "3:4"): "3072*4096",
    ("2K", "1:1"): "2048*2048",
    ("2K", "16:9"): "2688*1536",
    ("2K", "9:16"): "1536*2688",
    ("2K", "4:3"): "2368*1728",
    ("2K", "3:4"): "1728*2368",
    ("1K", "1:1"): "1280*1280",
    ("1K", "16:9"): "1696*960",
    ("1K", "9:16"): "960*1696",
    ("1K", "4:3"): "1472*1104",
    ("1K", "3:4"): "1104*1472",
}

# 各档位总像素预算
_TIER_PIXELS: dict[str, int] = {
    "1K": 1280 * 1280,
    "2K": 2048 * 2048,
    "4K": 4096 * 4096,
}

# 可重试错误码
_RETRYABLE_CODES: frozenset[str] = frozenset(
    {
        "Throttling",
        "Throttling.RateQuota",
        "Throttling.AllocationQuota",
        "InternalError",
        "InternalError.Algo",
        "ResponseTimeout",
        "ServiceUnavailable",
    }
)

# 不可重试错误码（认证/配额类不在此列：标记三态 None，交框架在多 Key 时轮换重试）
_NON_RETRYABLE_CODES: frozenset[str] = frozenset(
    {
        "DataInspectionFailed",
        "InvalidParameter",
        "ModelNotFound",
        "BadRequest.EmptyBody",
    }
)


def _normalize_api_base(value: Any, default: str = _DEFAULT_API_BASE) -> str:
    """归一化 api_base：剥离端点后缀，返回不带尾斜杠的 base。"""
    base = str(value or "").strip().rstrip("/")
    if not base:
        return default
    for suffix in (_SYNC_ENDPOINT_PATH, "/api/v1"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    return base.rstrip("/") or default


def _resolve_api_base(settings: dict[str, Any], config: ApiRequestConfig) -> str:
    """决定最终 API Base：显式 api_base 优先，否则按 endpoint_mode 选默认端点。"""
    mode = str(settings.get("endpoint_mode") or "dashscope").strip().lower()
    default_base = _ENDPOINT_BASES.get(mode)
    if default_base is None:
        logger.warning(
            "[dashscope] endpoint_mode=%s 未知，已回退为 dashscope 官方端点",
            settings.get("endpoint_mode"),
        )
        default_base = _DEFAULT_API_BASE
    explicit = str(settings.get("api_base") or config.api_base or "").strip()
    if explicit:
        return _normalize_api_base(explicit, default_base)
    return default_base


def _normalize_ratio(value: Any) -> str:
    """将 'W:H' / 'W×H' / 'WxH' 归一化为 'W:H'，失败回退 1:1。"""
    text = str(value or "").strip().lower().replace("×", ":").replace("x", ":")
    parts = text.split(":", 1)
    if len(parts) == 2:
        try:
            w = int(parts[0].strip())
            h = int(parts[1].strip())
            if w > 0 and h > 0:
                return f"{w}:{h}"
        except (TypeError, ValueError):
            pass
    if text:
        logger.warning("[dashscope] aspect_ratio=%s 无法解析，已回退为 1:1", value)
    return "1:1"


def _to_wire_size(value: str) -> str | None:
    """将用户输入尺寸转为 wire 格式：1K/2K/4K 简写大写原样，WxH → W*H。"""
    text = (value or "").strip()
    if text.upper() in _SHORTHAND_SIZES:
        return text.upper()
    match = _SIZE_RE.match(text)
    if match:
        return f"{int(match.group(1))}*{int(match.group(2))}"
    logger.warning(
        "[dashscope] custom_size=%s 格式无法识别，已回退为 preset 模式", value
    )
    return None


def _compute_size(tier: str, rw: int, rh: int, max_area: int | None = None) -> str:
    """按档位像素预算推算表外比例的尺寸（16 对齐，钳位 [512, 4096]）。"""
    budget = _TIER_PIXELS.get(tier, _TIER_PIXELS["2K"])
    w, h = size_from_budget(budget, rw, rh)
    if max_area is not None and w * h > max_area:
        # 等比缩小并向下取 16 的倍数，确保面积严格不超过上限
        scale = math.sqrt(max_area / (w * h))
        w = max(512, int(w * scale) // 16 * 16)
        h = max(512, int(h * scale) // 16 * 16)
    logger.info(
        "[dashscope] 比例 %s:%s 不在推荐表，按 %s 档推算为 %s*%s", rw, rh, tier, w, h
    )
    return f"{w}*{h}"


def dashscope_reference_cap(model: str) -> int:
    """返回 DashScope 模型参考图编辑的官方输入张数硬上限。"""
    name = (model or "").strip().lower()
    if name.startswith("qwen-image-3.0"):
        return MAX_REFERENCE_IMAGES_DASHSCOPE_QWEN3
    if name.startswith(("qwen-image-3.5", "qwen-image-2.1")):
        return MAX_REFERENCE_IMAGES_DASHSCOPE_QWEN35
    return MAX_REFERENCE_IMAGES_DASHSCOPE


def _resolve_size(
    settings: dict[str, Any], config: ApiRequestConfig, model: str = ""
) -> str | None:
    """决定最终 size；返回 None 表示不发送该参数。"""
    if getattr(config, "suppress_resolution", False):
        return None

    tier = str(config.resolution or "2K").strip().upper()
    if tier not in _TIER_PIXELS:
        logger.warning("[dashscope] resolution=%s 非法，已回退为 2K", config.resolution)
        tier = "2K"

    model_lc = (model or "").strip().lower()
    is_wan27 = model_lc.startswith("wan2.7")
    is_qwen_verified = model_lc.startswith(_QWEN_VERIFIED_SIZE_PREFIXES)
    wan27_shorthand = False
    size_mode = str(settings.get("size_mode") or "preset").strip().lower()
    if size_mode == "custom":
        custom = str(settings.get("custom_size") or "").strip()
        custom_upper = custom.upper()
        if custom and custom_upper in _SHORTHAND_SIZES:
            if is_wan27:
                tier = custom_upper
                wan27_shorthand = True
            else:
                logger.warning(
                    "[dashscope] custom_size=%s 简写仅 wan2.7 支持，已按对应档位换算像素",
                    custom,
                )
                tier = custom_upper
        elif custom:
            wire = _to_wire_size(custom)
            if wire:
                if is_qwen_verified:
                    w, h = (int(part) for part in wire.split("*", 1))
                    if not (
                        _QWEN_MIN_AREA <= w * h <= _QWEN_MAX_AREA
                        and w <= h * 8
                        and h <= w * 8
                    ):
                        logger.warning(
                            "[dashscope] 模型 %s 自定义尺寸 %s 超出官方像素面积或比例范围，已回退为 2K",
                            model,
                            wire,
                        )
                        tier = "2K"
                    else:
                        return wire
                else:
                    return wire

    max_tier = _max_tier_for(
        model,
        has_reference=bool(getattr(config, "reference_images", None)),
        sequential=bool(settings.get("enable_sequential", False)),
    )
    if _TIER_PIXELS[tier] > _TIER_PIXELS[max_tier]:
        logger.info(
            "[dashscope] %s 分辨率上限为 %s，已从 %s 降档",
            model or "当前模型",
            max_tier,
            tier,
        )
        tier = max_tier

    if wan27_shorthand:
        return tier

    ratio = _normalize_ratio(config.aspect_ratio or "1:1")
    preset = _SIZE_TABLE.get((tier, ratio))
    if preset:
        return preset

    rw, rh = (int(part) for part in ratio.split(":", 1))
    return _compute_size(tier, rw, rh, _QWEN_MAX_AREA if is_qwen_verified else None)


def _coerce_n(value: Any, n_max: int) -> int:
    """解析 n；失败回退 1，越界钳位到 [1, n_max]。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return 1
    if n < 1 or n > n_max:
        logger.warning("[dashscope] n=%s 越界，已钳位到 [1, %d]", value, n_max)
    return max(1, min(n, n_max))


_MAX_SEED: int = 2147483647


def _coerce_seed(value: Any) -> int | None:
    """解析 seed；0 或非法返回 None（服务端随机），超出上限钳位。"""
    try:
        seed = int(value)
    except (TypeError, ValueError):
        return None
    if seed <= 0:
        return None
    if seed > _MAX_SEED:
        logger.warning("[dashscope] seed=%s 越界，已钳位到 %d", value, _MAX_SEED)
        return _MAX_SEED
    return seed


def _coerce_extend_mode(
    value: Any, has_reference: bool, allow_agent_with_reference: bool = False
) -> str:
    """解析 qwen 改写方式 direct/agent；agent 在带参考图时按模型支持范围回退 direct。"""
    mode = str(value or "direct").strip().lower()
    if mode not in ("direct", "agent"):
        logger.warning("[dashscope] prompt_extend_mode=%s 非法，已回退 direct", value)
        return "direct"
    if mode == "agent" and has_reference and not allow_agent_with_reference:
        logger.info("[dashscope] agent 改写仅文生图支持，已回退 direct")
        return "direct"
    return mode


def _parse_color_palette(value: Any) -> list[dict[str, str]] | None:
    """解析 wan2.7 配色 JSON；3-10 项、占比和 100%，非法返回 None 并告警。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        logger.warning("[dashscope] color_palette 不是合法 JSON，已忽略")
        return None
    if not isinstance(data, list) or not 3 <= len(data) <= 10:
        logger.warning("[dashscope] color_palette 需 3-10 项，已忽略")
        return None
    palette: list[dict[str, str]] = []
    total = 0.0
    for item in data:
        if not isinstance(item, dict):
            logger.warning("[dashscope] color_palette 项须为对象，已忽略")
            return None
        hex_val = str(item.get("hex") or "").strip()
        ratio = str(item.get("ratio") or "").strip()
        if not re.fullmatch(r"#?[0-9a-fA-F]{6}", hex_val):
            logger.warning("[dashscope] color_palette 色值 %s 非法，已忽略", hex_val)
            return None
        if not hex_val.startswith("#"):
            hex_val = "#" + hex_val
        try:
            pct = float(ratio.rstrip("%"))
        except ValueError:
            logger.warning("[dashscope] color_palette 占比 %s 非法，已忽略", ratio)
            return None
        if not math.isfinite(pct) or not 0 < pct <= 100:
            logger.warning(
                "[dashscope] color_palette 占比 %s 须为 0-100 的有限正数，已忽略", ratio
            )
            return None
        total += pct
        palette.append({"hex": hex_val.upper(), "ratio": f"{pct:g}%"})
    if abs(total - 100.0) > 0.5:
        logger.warning(
            "[dashscope] color_palette 占比和须为 100%%（当前 %.2f），已忽略", total
        )
        return None
    return palette


def _build_api_error(code: str, message: str, http_status: int | None) -> APIError:
    """根据 DashScope 错误码构建带重试语义的 APIError。

    未知错误码 retryable=None，交框架通用逻辑判断（多 Key 轮换、5xx/429 重试等）。
    """
    retryable: bool | None = None
    if code in _RETRYABLE_CODES:
        retryable = True
    elif code in _NON_RETRYABLE_CODES:
        retryable = False
    return APIError(
        f"DashScope 图像生成失败: {message}",
        http_status,
        "api_error",
        code,
        retryable=retryable,
    )


class DashScopeProvider:
    """DashScope ``multimodal-generation/generation`` 同步端点实现。"""

    name = "dashscope"

    async def build_request(
        self, *, client: Any, config: ApiRequestConfig
    ) -> ProviderRequest:  # noqa: ANN401
        settings: dict[str, Any] = (
            getattr(config, "provider_settings", None)
            or getattr(client, "dashscope_settings", None)
            or {}
        )

        api_base = _resolve_api_base(settings, config)
        url = f"{api_base}{_SYNC_ENDPOINT_PATH}"

        if not config.api_key:
            raise APIError(
                "DashScope 缺少 API Key，请在 provider_overrides.dashscope.api_keys 中配置",
                None,
                "missing_api_key",
                retryable=False,
            )

        prompt = (config.prompt or "").strip()
        if not prompt:
            raise APIError(
                "DashScope 需要非空 prompt", None, "empty_prompt", retryable=False
            )

        model = (
            str(settings.get("model") or config.model or _DEFAULT_MODEL).strip()
            or _DEFAULT_MODEL
        )

        content: list[dict[str, Any]] = [{"text": prompt}]
        image_values = await self._prepare_image_values(client=client, config=config)
        for value in image_values:
            content.append({"image": value})

        model_lc = model.lower()
        is_wan27 = model_lc.startswith("wan2.7")
        is_zimage = model_lc.startswith("z-image")
        is_qwen21 = model_lc.startswith("qwen-image-2.1")
        is_qwen35 = model_lc.startswith("qwen-image-3.5")
        is_qwen_thinking = model_lc.startswith(
            ("qwen-image-3.0", "qwen-image-2.1", "qwen-image-3.5")
        )
        enable_seq = is_wan27 and bool(settings.get("enable_sequential", False))

        params: dict[str, Any] = {}

        size = _resolve_size(settings, config, model)
        if size:
            params["size"] = size

        # n 上限按模型分级
        if enable_seq:
            n_max = 12
        elif is_wan27:
            n_max = 4
        elif model_lc.startswith(
            (
                "qwen-image-2.0",
                "qwen-image-2.1",
                "qwen-image-3.0",
                "qwen-image-3.5",
            )
        ):
            n_max = 6
        else:
            n_max = 1
        params["n"] = _coerce_n(settings.get("n", 1), n_max)
        seed = _coerce_seed(settings.get("seed", 0))
        if seed is not None:
            params["seed"] = seed

        if is_zimage:
            # z-image-turbo 仅文生图：不支持 watermark/negative_prompt
            if settings.get("watermark"):
                logger.info("[dashscope] %s 不支持 watermark，已忽略", model)
            if settings.get("negative_prompt"):
                logger.info("[dashscope] %s 不支持 negative_prompt，已忽略", model)
            params["prompt_extend"] = bool(settings.get("prompt_extend", False))
        else:
            params["watermark"] = bool(settings.get("watermark", False))

            neg = str(settings.get("negative_prompt") or "").strip()
            if neg:
                if is_wan27 or is_qwen21 or is_qwen35:
                    logger.info("[dashscope] %s 不支持 negative_prompt，已忽略", model)
                else:
                    params["negative_prompt"] = neg

            if is_wan27:
                if enable_seq:
                    # 与 thinking_mode 互斥
                    params["enable_sequential"] = True
                else:
                    params["thinking_mode"] = bool(settings.get("thinking_mode", True))
                    palette = _parse_color_palette(settings.get("color_palette"))
                    if palette:
                        params["color_palette"] = palette
            else:
                if settings.get("enable_sequential"):
                    logger.info("[dashscope] enable_sequential 仅 wan2.7 支持，已忽略")
                # 服务端默认 true，需显式关闭
                params["prompt_extend"] = bool(settings.get("prompt_extend", False))
                if is_qwen_thinking and params["prompt_extend"]:
                    params["prompt_extend_mode"] = _coerce_extend_mode(
                        settings.get("prompt_extend_mode"),
                        bool(image_values),
                        allow_agent_with_reference=is_qwen35,
                    )
                    params["enable_thinking"] = bool(
                        settings.get("enable_thinking", True)
                    )

        # 仅 qwen-image-3.5 支持的透明背景与持续编辑，二者互斥且持续编辑必须带参考图
        force_rgba = bool(settings.get("force_rgba", False))
        consistent_edit = bool(settings.get("consistent_edit", False))
        if (force_rgba or consistent_edit) and not is_qwen35:
            logger.info(
                "[dashscope] force_rgba / consistent_edit 仅 qwen-image-3.5 支持，已忽略（当前模型 %s）",
                model,
            )
            force_rgba = False
            consistent_edit = False
        if force_rgba and consistent_edit:
            logger.warning(
                "[dashscope] consistent_edit 与 force_rgba 互斥，已优先启用 force_rgba 并关闭 consistent_edit"
            )
            consistent_edit = False
        if consistent_edit and not image_values:
            logger.warning(
                "[dashscope] consistent_edit 必须搭配参考图，无参考图已回退关闭"
            )
            consistent_edit = False
        if force_rgba:
            params["force_rgba"] = True
        if consistent_edit:
            params["consistent_edit"] = True

        payload: dict[str, Any] = {
            "model": model,
            "input": {"messages": [{"role": "user", "content": content}]},
            "parameters": params,
        }

        headers = {
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": "application/json",
        }

        logger.debug(
            "[dashscope] build_request: url=%s model=%s size=%s n=%s refs=%d",
            url,
            model,
            params.get("size"),
            params["n"],
            len(image_values),
        )
        return ProviderRequest(url=url, headers=headers, payload=payload)

    async def _prepare_image_values(
        self, *, client: Any, config: ApiRequestConfig
    ) -> list[str]:  # noqa: ANN401
        """将参考图转换为 URL / data URI 列表（不支持 file://，本地路径转 base64）。"""
        refs = config.reference_images or []
        settings = getattr(config, "provider_settings", None) or {}
        model = (
            str(settings.get("model") or getattr(config, "model", "") or "")
            .strip()
            .lower()
        )
        if model.startswith("z-image") and refs:
            # 防护：z-image 系列不支持图像输入，直接报错避免无效消耗
            raise APIError(
                "z-image 系列模型不支持参考图，请改用 wan2.7 / qwen-image 系列或去掉参考图",
                None,
                "invalid_reference_image",
                retryable=False,
            )
        model_cap = dashscope_reference_cap(model)
        try:
            user_max = int(settings.get("max_reference_images", model_cap))
        except (TypeError, ValueError):
            user_max = model_cap
        max_count = max(1, min(user_max, model_cap))
        return await resolve_reference_api_values(
            client,
            config,
            refs,
            max_count=max_count,
            log_prefix="[dashscope] ",
            error_label="dashscope",
        )

    async def parse_response(
        self,
        *,
        client: Any,
        response_data: dict[str, Any],
        session: aiohttp.ClientSession,
        api_base: str | None = None,
        http_status: int | None = None,
        request_config: ApiRequestConfig | None = None,
        is_retry: bool = False,
    ) -> tuple[list[str], list[str], str | None, str | None]:  # noqa: ANN401
        if not isinstance(response_data, dict):
            raise APIError(
                "DashScope API 返回了非预期格式的响应，请稍后重试。",
                http_status,
                "invalid_response",
                retryable=True,
            )

        # 错误优先：DashScope 错误体顶层 code 非空
        code = str(response_data.get("code") or "").strip()
        if code:
            message = str(response_data.get("message") or "未知错误")
            raise _build_api_error(code, message, http_status)

        remote_urls: list[str] = []
        text_parts: list[str] = []
        output = response_data.get("output")
        choices = output.get("choices") if isinstance(output, dict) else None
        if isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                message_obj = choice.get("message")
                if not isinstance(message_obj, dict):
                    continue
                content = message_obj.get("content")
                if not isinstance(content, list):
                    continue
                for item in content:
                    if not isinstance(item, dict):
                        continue
                    image = item.get("image")
                    if isinstance(image, str) and image:
                        remote_urls.append(image)
                        continue
                    text = item.get("text")
                    if isinstance(text, str) and text:
                        text_parts.append(text)

        text_content = "\n".join(text_parts) or None

        usage = response_data.get("usage")
        if isinstance(usage, dict):
            logger.debug(
                "[dashscope] usage: image_count=%s input_tokens=%s output_tokens=%s",
                usage.get("image_count"),
                usage.get("input_tokens"),
                usage.get("output_tokens"),
            )

        image_urls: list[str] = []
        image_paths: list[str] = []
        # URL 24 小时过期，一律尝试下载落盘；失败兜底直链
        for remote_url in dict.fromkeys(remote_urls):
            image_path = None
            try:
                _, image_path = await client._download_image(
                    remote_url,
                    session,
                    use_cache=False,
                    request_config=request_config,
                    proxy=client._request_http_proxy(request_config),
                )
            except Exception as e:
                logger.warning("[dashscope] 图片下载失败，回退直链: %s", e)
            if image_path:
                image_urls.append(image_path)
                image_paths.append(image_path)
            else:
                image_urls.append(remote_url)

        if not image_urls:
            raise APIError(
                "DashScope 未返回图片数据",
                http_status,
                "no_image",
                retryable=False,
            )

        logger.debug("[dashscope] 共 %d 张图片", len(image_urls))
        return image_urls, image_paths, text_content, None
