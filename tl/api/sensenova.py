"""SenseNova（商汤日日新）图像生成供应商实现。

支持 sensenova-u1.6 系列（默认 sensenova-u1.6-lite）与 sensenova-u1-pro。
无参考图走 /v1/images/generations，有参考图走 /v1/images/edits。
"""

from __future__ import annotations

from typing import Any

import aiohttp
from astrbot.api import logger

from ..api_types import APIError, ApiRequestConfig
from ..tl_utils import save_base64_image
from .base import ProviderRequest
from .param_utils import ensure_prompt_length
from .provider_limits import MAX_REFERENCE_IMAGES_SENSENOVA
from .reference_values import resolve_reference_api_values

# 官方默认 API Base
_DEFAULT_API_BASE: str = "https://token.sensenova.cn"

# 默认模型
_DEFAULT_MODEL: str = "sensenova-u1.6-lite"

# 官方当前在用的图像模型系列前缀（旧 U1.5 系列已下架）
_SUPPORTED_MODEL_PREFIXES: tuple[str, ...] = ("sensenova-u1.6", "sensenova-u1-pro")

# 提示词硬上限
_PROMPT_MAX_CHARS: int = 4096

# 图像尺寸约束：32 的倍数，[512, 4096]，比例上限 3:1
_DIM_MIN: int = 512
_DIM_MAX: int = 4096
_DIM_STEP: int = 32
_MAX_RATIO: float = 3.0

# 分辨率档位 → 像素预算
_TIER_PIXELS: dict[str, int] = {
    "1K": 1024 * 1024,
    "2K": 2048 * 2048,
    "4K": 4096 * 4096,
}


def _is_supported_model(model: str) -> bool:
    """判断模型是否为当前官方支持的前缀系列。"""
    return (model or "").strip().lower().startswith(_SUPPORTED_MODEL_PREFIXES)


def _normalize_aspect_ratio(value: Any) -> str | None:
    """将 'WxH' / 'W×H' / 'W:H' 归一化为 'W:H'。"""
    if value is None:
        return None
    text = str(value).strip().lower().replace("×", ":").replace("x", ":")
    if ":" not in text:
        return None
    parts = text.split(":", 1)
    try:
        w = int(parts[0].strip())
        h = int(parts[1].strip())
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    return f"{w}:{h}"


def _round_to_step(value: float, step: int, lo: int, hi: int) -> int:
    clamped = max(lo, min(int(round(value / step)) * step, hi))
    return max(lo, clamped)


def _resolve_size(
    *,
    resolution: Any,
    aspect_ratio: str | None,
) -> str:
    """按分辨率档位与长宽比换算官方合法的 32 倍数尺寸（[512, 4096]，比例 ≤ 3:1）。"""
    tier = str(resolution or "2K").strip().upper()
    budget = _TIER_PIXELS.get(tier)
    if budget is None:
        logger.warning("[sensenova] resolution=%s 非法，已回退为 2K", resolution)
        budget = _TIER_PIXELS["2K"]

    ratio = _normalize_aspect_ratio(aspect_ratio)
    if ratio:
        w_str, h_str = ratio.split(":", 1)
        w_h = int(w_str) / int(h_str)
    else:
        w_h = 1.0
    w_h = max(1.0 / _MAX_RATIO, min(w_h, _MAX_RATIO))

    width = _round_to_step((budget * w_h) ** 0.5, _DIM_STEP, _DIM_MIN, _DIM_MAX)
    height = _round_to_step((budget / w_h) ** 0.5, _DIM_STEP, _DIM_MIN, _DIM_MAX)
    # 单边触顶（如 4K 非方形）时按请求比例重算另一边，避免独立钳位导致比例失真
    if width == _DIM_MAX and height < _DIM_MAX:
        height = _round_to_step(width / w_h, _DIM_STEP, _DIM_MIN, _DIM_MAX)
    elif height == _DIM_MAX and width < _DIM_MAX:
        width = _round_to_step(height * w_h, _DIM_STEP, _DIM_MIN, _DIM_MAX)
    # 独立四舍五入在 3:1 边界可能略超比例上限，对齐为精确的 3:1 或 1:3
    if width > height * 3:
        width = height * 3
    elif height > width * 3:
        height = width * 3
    return f"{width}x{height}"


def _ensure_v1_endpoint(api_base: str, resource: str = "images/generations") -> str:
    base = (api_base or "").strip().rstrip("/")
    if not base:
        base = _DEFAULT_API_BASE
    if base.endswith("/v1"):
        return f"{base}/{resource}"
    return f"{base}/v1/{resource}"


class SenseNovaProvider:
    name = "sensenova"

    async def build_request(
        self, *, client: Any, config: ApiRequestConfig
    ) -> ProviderRequest:  # noqa: ANN401
        settings: dict[str, Any] = (
            getattr(config, "provider_settings", None)
            or getattr(client, "sensenova_settings", None)
            or {}
        )

        api_base = config.api_base or settings.get("api_base") or _DEFAULT_API_BASE

        if not config.api_key:
            raise APIError(
                "SenseNova 缺少 API Key，请在 provider_overrides.sensenova.api_keys 中配置",
                None,
                "missing_api_key",
                retryable=False,
            )

        prompt = (config.prompt or "").strip()
        if not prompt:
            raise APIError(
                "SenseNova 需要非空 prompt", None, "empty_prompt", retryable=False
            )

        model = (
            config.model or settings.get("model") or _DEFAULT_MODEL
        ).strip() or _DEFAULT_MODEL

        if _is_supported_model(model):
            if config.reference_images:
                images = await self._resolve_edit_images(client=client, config=config)
                return self._build_edit_request(
                    api_base=str(api_base),
                    settings=settings,
                    config=config,
                    model=model,
                    prompt=prompt,
                    images=images,
                )
            return self._build_generation_request(
                api_base=str(api_base),
                settings=settings,
                config=config,
                model=model,
                prompt=prompt,
            )
        raise APIError(
            "SenseNova 当前仅支持 sensenova-u1.6-lite / sensenova-u1-pro（旧版 "
            "sensenova-u1.5 系列已官方下架），请修改 model 配置",
            None,
            "unsupported_model",
            retryable=False,
        )

    # ------------------------------------------------------------------
    # sensenova-u1.6 / sensenova-u1-pro（生成 + 编辑）
    # ------------------------------------------------------------------

    def _common_payload(
        self,
        *,
        settings: dict[str, Any],
        model: str,
        prompt: str,
    ) -> dict[str, Any]:
        ensure_prompt_length(prompt, max_chars=_PROMPT_MAX_CHARS, provider="SenseNova")
        output_format = str(settings.get("output_format") or "png").strip().lower()
        if output_format not in {"png", "jpeg", "webp"}:
            logger.warning(
                "[sensenova] output_format=%s 无效，已回退为 png",
                settings.get("output_format"),
            )
            output_format = "png"
        is_u1_pro = model.strip().lower().startswith("sensenova-u1-pro")
        prompt_extend = bool(settings.get("prompt_extend", False))
        if is_u1_pro and not prompt_extend:
            logger.warning(
                "[sensenova] %s 仅支持 prompt_extend=true，已自动开启",
                model,
            )
            prompt_extend = True
        return {
            "model": model,
            "prompt": prompt,
            # 服务端默认添加水印，按插件约定默认关闭并显式发送
            "watermark": bool(settings.get("watermark", False)),
            "response_format": str(settings.get("response_format") or "b64_json"),
            "prompt_extend": prompt_extend,
            "output_format": output_format,
        }

    def _build_generation_request(
        self,
        *,
        api_base: str,
        settings: dict[str, Any],
        config: ApiRequestConfig,
        model: str,
        prompt: str,
    ) -> ProviderRequest:
        url = _ensure_v1_endpoint(api_base)
        payload = self._common_payload(settings=settings, model=model, prompt=prompt)
        payload["size"] = _resolve_size(
            resolution=config.resolution, aspect_ratio=config.aspect_ratio
        )

        headers = {
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": "application/json",
        }
        logger.debug(
            "[sensenova] build_request: url=%s model=%s size=%s prompt_len=%s",
            url,
            model,
            payload["size"],
            len(prompt),
        )
        return ProviderRequest(url=url, headers=headers, payload=payload)

    def _build_edit_request(
        self,
        *,
        api_base: str,
        settings: dict[str, Any],
        config: ApiRequestConfig,
        model: str,
        prompt: str,
        images: list[str],
    ) -> ProviderRequest:
        if not images:
            raise APIError(
                "SenseNova 编辑接口需要至少一张有效参考图",
                None,
                "invalid_reference_image",
                retryable=False,
            )
        url = _ensure_v1_endpoint(api_base, resource="images/edits")
        payload = self._common_payload(settings=settings, model=model, prompt=prompt)
        payload["images"] = [{"image_url": value} for value in images]

        # 编辑接口：size 留空时由服务端自动适配主图
        if not getattr(config, "suppress_resolution", False):
            payload["size"] = _resolve_size(
                resolution=config.resolution, aspect_ratio=config.aspect_ratio
            )

        headers = {
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": "application/json",
        }
        return ProviderRequest(url=url, headers=headers, payload=payload)

    async def _resolve_edit_images(
        self, *, client: Any, config: ApiRequestConfig
    ) -> list[str]:
        return await resolve_reference_api_values(
            client,
            config,
            config.reference_images or [],
            max_count=MAX_REFERENCE_IMAGES_SENSENOVA,
            log_prefix="[sensenova] ",
            error_label="sensenova",
        )

    # ------------------------------------------------------------------
    # parse_response
    # ------------------------------------------------------------------

    async def parse_response(
        self,
        *,
        client: Any,
        response_data: dict[str, Any],
        session: aiohttp.ClientSession,
        api_base: str | None = None,
        http_status: int | None = None,
        request_config: ApiRequestConfig | None = None,
    ) -> tuple[list[str], list[str], str | None, str | None]:  # noqa: ANN401
        image_urls: list[str] = []
        image_paths: list[str] = []

        data = response_data.get("data")
        if not isinstance(data, list) or not data:
            error_obj = response_data.get("error")
            if error_obj:
                error_msg = (
                    error_obj.get("message", "未知错误")
                    if isinstance(error_obj, dict)
                    else str(error_obj)
                )
                raise APIError(
                    f"SenseNova 图像生成失败: {error_msg}",
                    http_status,
                    "api_error",
                    error_obj.get("code") if isinstance(error_obj, dict) else None,
                    retryable=False,
                )
            raise APIError(
                "SenseNova 响应缺少 data 字段",
                http_status,
                "invalid_response",
                retryable=True,
            )
        response_output_format = (
            str(response_data.get("output_format") or "").strip().lower()
        )
        request_output_format = ""
        if request_config is not None:
            request_settings = getattr(request_config, "provider_settings", None) or {}
            request_output_format = (
                str(
                    getattr(request_config, "output_format", None)
                    or (
                        request_settings.get("output_format")
                        if isinstance(request_settings, dict)
                        else ""
                    )
                    or ""
                )
                .strip()
                .lower()
            )
        save_extension = (
            response_output_format
            if response_output_format in {"png", "jpeg", "jpg", "webp"}
            else (
                request_output_format
                if request_output_format in {"png", "jpeg", "jpg", "webp"}
                else "png"
            )
        )
        usage = response_data.get("usage")
        images_count = usage.get("images_count") if isinstance(usage, dict) else None
        logger.debug(
            "[sensenova] 响应元数据: size=%s images_count=%s",
            response_data.get("size"),
            images_count,
        )

        for item in data:
            if not isinstance(item, dict):
                continue
            url = item.get("url")
            if isinstance(url, str) and url:
                if client._request_has_proxy(request_config):
                    _, image_path = await client._download_image(
                        url,
                        session,
                        use_cache=False,
                        request_config=request_config,
                        proxy=client._request_http_proxy(request_config),
                    )
                    if image_path:
                        image_urls.append(image_path)
                        image_paths.append(image_path)
                    continue
                image_urls.append(url)
                logger.debug("[sensenova] 图片 URL: %s...", url[:80])
                continue
            b64 = item.get("b64_json")
            if isinstance(b64, str) and b64:
                saved = await save_base64_image(b64, save_extension)
                if saved:
                    image_urls.append(saved)
                    image_paths.append(saved)

        if not image_urls:
            raise APIError(
                "SenseNova 未返回图片数据",
                http_status,
                "no_image",
                retryable=False,
            )

        logger.debug("[sensenova] 共 %d 张图片", len(image_urls))
        return image_urls, image_paths, None, None
