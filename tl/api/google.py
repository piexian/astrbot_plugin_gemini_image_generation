"""Google/Gemini 官方接口供应商实现。"""

from __future__ import annotations

import asyncio
import base64
import time
from typing import Any

import aiohttp
from astrbot.api import logger

from ..api_types import APIError, ApiRequestConfig
from ..provider_capabilities import gemini_image_family, google_reference_cap
from ..thought_signature import log_thought_signature_debug
from ..tl_utils import get_temp_dir, save_base64_image
from .base import ProviderRequest
from .reference_intake import announce_reference_intake

# 3-pro-image 官方固定 HIGH，2.5 系不支持思考等级，因此不列入可选表。
_THINKING_LEVELS_BY_FAMILY: dict[str, tuple[str, ...]] = {
    "nb3": ("minimal", "medium", "high"),
    "nb21": ("minimal", "medium", "high"),
    "flash31": ("minimal", "high"),
    "lite": ("minimal", "high"),
}


def _structure_summary(value: Any, depth: int = 0) -> str:
    """结构摘要：仅含类型、键名与计数，字符串只记长度，Base64 不进日志。"""
    if isinstance(value, str):
        return f"str(len={len(value)})"
    if value is None or isinstance(value, (bool, int, float)):
        return repr(value)
    if isinstance(value, dict):
        if depth >= 3:
            return f"dict(keys={list(value.keys())[:8]})"
        head = ",".join(
            f"{key}:{_structure_summary(item, depth + 1)}"
            for key, item in list(value.items())[:8]
        )
        tail = ",…" if len(value) > 8 else ""
        return "{" + head + tail + "}"
    if isinstance(value, (list, tuple)):
        if not value:
            return "[]"
        if depth >= 3:
            return f"list(len={len(value)})"
        head = ",".join(_structure_summary(item, depth + 1) for item in value[:3])
        tail = ",…" if len(value) > 3 else ""
        return "[" + head + tail + "]"
    return type(value).__name__


class GoogleProvider:
    name = "google"

    async def build_request(
        self, *, client: Any, config: ApiRequestConfig
    ) -> ProviderRequest:  # noqa: ANN401
        api_base = (config.api_base or "").rstrip("/")
        default_base = getattr(
            client,
            "GOOGLE_API_BASE",
            "https://generativelanguage.googleapis.com/v1beta",
        )

        if api_base:
            base = api_base
            logger.debug(f"使用自定义 API Base: {base}")
        else:
            base = default_base
            logger.debug(f"使用默认 API Base (google): {base}")

        # 自定义根地址自动补 v1beta；已带版本前缀（含 /antigravity/v1beta 反代入口）直接拼接
        if not config.api_base or base == default_base:
            url = f"{base}/models/{config.model}:generateContent"
        elif not any(base.endswith(suffix) for suffix in ["/v1beta", "/v1"]):
            url = f"{base}/v1beta/models/{config.model}:generateContent"
            logger.debug("为Google API自动添加v1beta前缀")
        else:
            url = f"{base}/models/{config.model}:generateContent"
            logger.debug("使用已包含版本前缀的Google API地址")

        payload = await self._prepare_payload(client=client, config=config)
        headers = {
            "x-goog-api-key": config.api_key or "",
            "Content-Type": "application/json",
        }
        logger.debug(f"智能构建API URL: {url}")
        return ProviderRequest(url=url, headers=headers, payload=payload)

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
        # 解析逻辑在本文件内实现，但会复用 client 上的通用能力。
        return await self._parse_gresponse(
            client=client,
            response_data=response_data,
            session=session,
            request_config=request_config,
        )

    async def _prepare_payload(
        self, *, client: Any, config: ApiRequestConfig
    ) -> dict[str, Any]:  # noqa: ANN401
        logger.debug(
            "[google] 构建 payload: model=%s refs=%s force_b64=%s aspect=%s res=%s",
            config.model,
            len(config.reference_images or []),
            config.image_input_mode,
            config.aspect_ratio,
            config.resolution,
        )
        parts: list[dict[str, Any]] = [{"text": config.prompt}]

        added_refs = 0
        fail_reasons: list[str] = []
        max_ref_images = google_reference_cap(config.model)
        total_ref_count, processed_ref_count = announce_reference_intake(
            config.reference_images,
            max_ref_images,
        )
        total_start = time.perf_counter()

        if config.reference_images:
            for idx, image_input in enumerate(config.reference_images[:max_ref_images]):
                image_str = str(image_input).strip()
                logger.debug(
                    "[google] 处理参考图 idx=%s type=%s preview=%s",
                    idx,
                    type(image_input),
                    image_str[:120],
                )

                mime_type, data, is_url = await client._process_reference_image(
                    image_input, idx, config.image_input_mode
                )

                if not data:
                    if is_url:
                        parts.append({"fileData": {"fileUri": image_str}})
                        added_refs += 1
                        logger.info(
                            "[google] URL 下载失败，改用 fileData 传输 idx=%s url=%s",
                            idx,
                            image_str[:80],
                        )
                        continue

                    data = image_str
                    mime_type = client._ensure_mime_type(mime_type)
                    logger.debug(
                        "[google] 转换失败，直接透传原始数据 idx=%s preview=%s",
                        idx,
                        image_str[:80],
                    )

                validated_data, is_valid = client._validate_b64_with_fallback(
                    data, context="google-inline"
                )

                if not is_valid and is_url:
                    parts.append({"fileData": {"fileUri": image_str}})
                    added_refs += 1
                    logger.info(
                        "[google] base64 校验失败，改用 fileData 传输 idx=%s url=%s",
                        idx,
                        image_str[:80],
                    )
                    continue

                if not is_valid:
                    fail_reasons.append(f"图片{idx + 1}: base64校验失败")
                    logger.debug(
                        "[google] 参考图 idx=%s base64 校验失败且非URL，跳过",
                        idx,
                    )
                    continue

                mime_type = client._ensure_mime_type(mime_type)
                size_kb = len(validated_data) // 1024 if validated_data else 0
                logger.info(
                    f"📎 图片 {idx + 1}/{processed_ref_count} 已加入发送请求 ({mime_type}, {size_kb}KB)"
                )
                logger.debug(
                    "[google] 成功处理参考图 idx=%s mime=%s size=%s",
                    idx,
                    mime_type,
                    len(validated_data) if validated_data else 0,
                )

                parts.append(
                    {"inlineData": {"mimeType": mime_type, "data": validated_data}}
                )
                added_refs += 1

        # 输出最终统计
        if processed_ref_count > 0:
            total_elapsed_ms = (time.perf_counter() - total_start) * 1000
            if added_refs > 0:
                logger.info(
                    f"📎 参考图片处理完成：{added_refs}/{processed_ref_count} 张已成功加入发送请求，耗时 {total_elapsed_ms:.0f}ms"
                )
            else:
                logger.info(
                    f"📎 参考图片处理完成：0/{processed_ref_count} 张成功，全部未能加入发送请求，耗时 {total_elapsed_ms:.0f}ms"
                )

        if config.reference_images and added_refs == 0:
            raise APIError(
                "参考图全部无效或下载失败，请重新发送图片后重试。"
                + (f" 详情: {'; '.join(fail_reasons[:3])}" if fail_reasons else ""),
                None,
                "invalid_reference_image",
            )

        family = gemini_image_family(config.model)

        contents = [{"role": "user", "parts": parts}]

        generation_config: dict[str, Any] = {"responseModalities": ["TEXT", "IMAGE"]}

        modalities_map = {
            "TEXT": ["TEXT"],
            "IMAGE": ["IMAGE"],
            "TEXT_IMAGE": ["TEXT", "IMAGE"],
        }

        modalities = modalities_map.get(config.response_modalities, ["TEXT", "IMAGE"])

        if "IMAGE" not in modalities:
            logger.warning("配置中缺少 IMAGE modality，自动添加以支持图像生成")
            modalities.append("IMAGE")

        if "TEXT" not in modalities:
            logger.debug("添加 TEXT modality 以提供更好的兼容性")
            modalities.append("TEXT")

        generation_config["responseModalities"] = modalities
        logger.debug(f"响应模态: {modalities}")

        image_config: dict[str, Any] = {}

        _res_key = (config.resolution_param_name or "").strip()
        resolution_key = _res_key if _res_key else "imageSize"
        _aspect_key = (config.aspect_ratio_param_name or "").strip()
        aspect_ratio_key = _aspect_key if _aspect_key else "aspectRatio"

        if config.resolution and family != "legacy2_5":
            # 2.5 系固定 ~1K 输出，无 image_size 档位：不注入分辨率
            resolution = config.resolution.upper()

            if resolution in ["1K", "1024X1024"]:
                image_config[resolution_key] = "1K"
                logger.debug(f"设置图像尺寸: 1K (参数名: {resolution_key})")
            elif resolution in ["2K", "2048X2048"]:
                image_config[resolution_key] = "2K"
                logger.debug(f"设置图像尺寸: 2K (参数名: {resolution_key})")
            elif resolution in ["4K", "4096X4096"]:
                image_config[resolution_key] = "4K"
                logger.debug(f"设置图像尺寸: 4K (参数名: {resolution_key})")
            elif resolution == "8K":
                if family == "nb3":
                    image_config[resolution_key] = "8K"
                    logger.debug(f"设置图像尺寸: 8K (参数名: {resolution_key})")
                else:
                    fallback_resolution = "1K" if family == "lite" else "4K"
                    image_config[resolution_key] = fallback_resolution
                    logger.warning(
                        "[google] %s 不支持 8K 分辨率，已降级为 %s",
                        config.model,
                        fallback_resolution,
                    )
            else:
                image_config[resolution_key] = config.resolution
                logger.debug(
                    f"设置图像尺寸: {config.resolution} (参数名: {resolution_key})"
                )

        if config.aspect_ratio:
            ratio = config.aspect_ratio.strip()
            image_config[aspect_ratio_key] = ratio
            logger.debug(f"设置长宽比: {ratio} (参数名: {aspect_ratio_key})")

        settings = config.provider_settings or {}
        background = str(settings.get("background") or "").strip().lower()
        if background not in ("", "auto"):
            if background in ("transparent", "opaque") and family == "nb3":
                image_config["background"] = background
            else:
                logger.warning(
                    "[google] 已忽略 background=%s：%s 不支持 background 或配置值非法",
                    background,
                    config.model,
                )

        if image_config:
            # Gemini REST API 统一 camelCase：imageConfig 参数默认 imageSize/aspectRatio
            generation_config["imageConfig"] = image_config

        thinking_level = str(settings.get("thinking_level") or "").strip().lower()
        if thinking_level:
            if thinking_level in _THINKING_LEVELS_BY_FAMILY.get(family, ()):
                generation_config["thinkingConfig"] = {
                    "thinkingLevel": thinking_level.upper()
                }
            else:
                logger.warning(
                    "[google] %s 不支持 thinking_level=%s，已忽略",
                    config.model,
                    thinking_level,
                )

        if family in ("nb3", "nb21"):
            if (
                config.temperature is not None and config.temperature != 0.7
            ) or config.seed is not None:
                logger.warning(
                    "[google] %s 不支持 temperature/seed，已忽略 "
                    "temperature=%s seed=%s",
                    config.model,
                    config.temperature,
                    config.seed,
                )
        else:
            if config.temperature is not None:
                generation_config["temperature"] = config.temperature
            if config.seed is not None:
                generation_config["seed"] = config.seed
        if config.safety_settings:
            generation_config["safetySettings"] = config.safety_settings

        tools: list[dict[str, Any]] = []
        if config.enable_grounding:
            if family in ("lite", "legacy2_5"):
                logger.warning(
                    "[google] %s 不支持 Google 搜索接地，已忽略", config.model
                )
            else:
                tools.append({"googleSearch": {}})

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": generation_config,
        }

        if tools:
            payload["tools"] = tools

        if "imageConfig" in generation_config:
            logger.debug(f"实际发送的 imageConfig: {generation_config['imageConfig']}")

        return payload

    async def _parse_gresponse(
        self,
        *,
        client: Any,
        response_data: dict[str, Any],
        session: aiohttp.ClientSession,
        request_config: ApiRequestConfig | None = None,
    ) -> tuple[list[str], list[str], str | None, str | None]:  # noqa: ANN401
        parse_start = asyncio.get_running_loop().time()
        logger.debug("开始解析API响应数据...")

        if not isinstance(response_data, dict):
            logger.warning(
                f"Google 响应不是对象而是 {type(response_data).__name__}，"
                f"结构摘要: {_structure_summary(response_data)[:400]}"
            )
            raise APIError(
                f"图像生成失败：响应结构异常（响应不是对象而是 {type(response_data).__name__}）",
                None,
                "invalid_response",
                retryable=False,
            )

        image_urls: list[str] = []
        image_paths: list[str] = []
        text_chunks: list[str] = []
        thought_signature = None
        fallback_texts = client._collect_fallback_texts(response_data)

        candidates_present = "candidates" in response_data
        candidates = response_data.get("candidates")
        candidates_type = type(candidates).__name__
        malformed_candidates = (
            candidates_present
            and candidates is not None
            and not isinstance(candidates, list)
        )
        if not isinstance(candidates, list):
            if candidates is not None:
                logger.warning(
                    f"Google 响应 candidates 不是列表而是 "
                    f"{type(candidates).__name__}，按无有效候选处理，"
                    f"结构摘要: {_structure_summary(response_data)[:400]}"
                )
            candidates = []

        if not candidates:
            logger.warning(
                "Google 响应没有可用 candidates，尝试从 fallback 文本提取图像"
            )
            appended = False
            if fallback_texts:
                appended = await client._append_images_from_texts(
                    fallback_texts,
                    image_urls,
                    image_paths,
                    session=session,
                    request_config=request_config,
                )
            if appended and (image_urls or image_paths):
                text_content = (
                    " ".join(t.strip() for t in fallback_texts if t and t.strip())
                    or None
                )
                return image_urls, image_paths, text_content, thought_signature

            if "promptFeedback" in response_data:
                feedback = response_data["promptFeedback"]
                logger.warning(f"请求被阻止: {feedback}")
            else:
                logger.error("响应中没有 candidates，fallback 提取也失败")
                logger.debug(f"响应结构摘要: {_structure_summary(response_data)}")
                logger.debug(f"fallback_texts 长度: {[len(t) for t in fallback_texts]}")
            if malformed_candidates:
                raise APIError(
                    "图像生成失败：响应结构异常（candidates 应为列表但实际为 "
                    f"{candidates_type}） | 结构摘要: "
                    f"{_structure_summary(response_data)[:200]}",
                    None,
                    "invalid_response",
                    retryable=False,
                )
            return [], [], None, None

        logger.debug(f"找到 {len(candidates)} 个候选结果")

        for idx, candidate in enumerate(candidates):
            if not isinstance(candidate, dict):
                logger.warning(
                    f"候选 {idx} 不是对象而是 {type(candidate).__name__}，"
                    f"跳过并继续处理后续候选"
                )
                continue

            finish_reason = candidate.get("finishReason")
            if finish_reason in ["SAFETY", "RECITATION"]:
                logger.warning(f"候选 {idx} 生成被阻止: {finish_reason}")
                continue

            if "content" in candidate:
                content = candidate["content"]
                if not isinstance(content, dict):
                    logger.warning(
                        f"候选 {idx} 的content不是对象而是 "
                        f"{type(content).__name__}，按空对象处理"
                    )
                    content = {}
            else:
                content = {}

            if "parts" in content:
                parts = content["parts"]
                if not isinstance(parts, list):
                    logger.warning(
                        f"候选 {idx} 的content.parts不是列表而是 "
                        f"{type(parts).__name__}，按空列表处理"
                    )
                    parts = []
            else:
                parts = []
            logger.debug(f"候选 {idx} 包含 {len(parts)} 个部分")

            for i, part in enumerate(parts):
                if not isinstance(part, dict):
                    logger.warning(
                        f"候选 {idx} 的第 {i} 个part不是对象而是 {type(part).__name__}，跳过"
                    )
                    continue
                try:
                    logger.debug(f"检查候选 {idx} 的第 {i} 个part: {list(part.keys())}")

                    if "thoughtSignature" in part and not thought_signature:
                        # 这里只保留原始签名供 Provider 协议层续传，不能把它当普通文本使用。
                        thought_signature = part["thoughtSignature"]
                        log_thought_signature_debug(
                            thought_signature,
                            scene=f"Google候选{idx}",
                        )

                    if "text" in part and isinstance(part.get("text"), str):
                        text_chunks.append(part.get("text", ""))

                    inline_data = part.get("inlineData") or part.get("inline_data")
                    if inline_data and not part.get("thought", False):
                        mime_type = (
                            inline_data.get("mimeType")
                            or inline_data.get("mime_type")
                            or "image/png"
                        )
                        base64_data = inline_data.get("data", "")

                        logger.debug(
                            f"🎯 找到图像数据 (候选{idx} 第{i + 1}部分): {mime_type}, 大小: {len(base64_data)} 字符"
                        )

                        if base64_data:
                            image_format = (
                                mime_type.split("/")[1] if "/" in mime_type else "png"
                            )

                            logger.debug("开始保存图像文件...")
                            save_start = asyncio.get_running_loop().time()

                            saved_path = await save_base64_image(
                                base64_data, image_format
                            )

                            save_end = asyncio.get_running_loop().time()
                            logger.debug(
                                f"✅ 图像保存完成，耗时: {save_end - save_start:.2f}秒"
                            )

                            if saved_path:
                                image_paths.append(saved_path)
                                image_urls.append(saved_path)
                            else:
                                try:
                                    # 使用 AstrBot 共享临时目录，由 AstrBot 统一清理
                                    temp_dir = get_temp_dir()
                                    tmp_path = (
                                        temp_dir
                                        / f"gem_inline_{int(time.time() * 1000)}.{image_format}"
                                    )
                                    cleaned = base64_data.strip().replace("\n", "")
                                    if ";base64," in cleaned:
                                        _, _, cleaned = cleaned.partition(";base64,")
                                    raw = base64.b64decode(cleaned, validate=False)
                                    tmp_path.write_bytes(raw)
                                    image_paths.append(str(tmp_path))
                                    image_urls.append(str(tmp_path))
                                    logger.debug(
                                        "⚠️ save_base64_image 失败，已使用宽松解码写入临时文件: %s",
                                        tmp_path,
                                    )
                                except Exception as e:
                                    logger.warning(
                                        "候选 %s 第 %s 部分 inlineData 解码失败，跳过：%s",
                                        idx,
                                        i + 1,
                                        e,
                                    )
                        else:
                            logger.warning(
                                f"候选 {idx} 的第 {i} 个part有inlineData但data为空"
                            )
                    elif "thought" in part and part.get("thought", False):
                        logger.debug(f"候选 {idx} 的第 {i} 个part是思考内容")
                    else:
                        logger.debug(
                            f"候选 {idx} 的第 {i} 个part不是图像也不是思考: {list(part.keys())}"
                        )
                except Exception as e:
                    logger.error(
                        f"处理候选 {idx} 的第 {i} 个part时出错: {e}", exc_info=True
                    )

        logger.debug(f"共找到 {len(image_paths)} 张图片")

        # 仅在结构化 inlineData 中未找到图片时，从文本中回退提取图片
        if not (image_urls or image_paths) and text_chunks:
            extracted_urls: list[str] = []
            extracted_paths: list[str] = []
            for chunk in text_chunks:
                extracted_urls.extend(client._find_image_urls_in_text(chunk))
                urls2, paths2 = await client._extract_from_content(chunk)
                extracted_urls.extend(urls2)
                extracted_paths.extend(paths2)

            if extracted_urls or extracted_paths:
                image_urls.extend(extracted_urls)
                image_paths.extend(extracted_paths)

        text_content = (
            " ".join(chunk for chunk in text_chunks if chunk).strip()
            if text_chunks
            else None
        )
        if text_content:
            logger.debug(f"找到文本内容: 长度 {len(text_content)}")

        if not (image_paths or image_urls) and fallback_texts:
            appended = await client._append_images_from_texts(
                fallback_texts,
                image_urls,
                image_paths,
                session=session,
                request_config=request_config,
            )
            if appended and not text_content:
                text_content = (
                    " ".join(t.strip() for t in fallback_texts if t and t.strip())
                    or text_content
                )

        if image_paths or image_urls:
            parse_end = asyncio.get_running_loop().time()
            logger.debug(f"API响应解析完成，总耗时: {parse_end - parse_start:.2f}秒")
            return image_urls, image_paths, text_content, thought_signature

        if text_content:
            logger.warning("API只返回了文本响应，未生成图像，将触发重试")
            logger.debug(f"响应结构摘要: {_structure_summary(response_data)}")
            raise APIError(
                f"图像生成失败：API只返回了文本响应，正在重试... | 结构摘要: {_structure_summary(response_data)[:200]}",
                500,
                "no_image_retry",
            )

        logger.warning(
            f"未在响应中找到图像数据，结构摘要: {_structure_summary(response_data)}"
        )
        raise APIError(
            f"图像生成失败：响应格式异常，未找到有效的图像数据 | 结构摘要: {_structure_summary(response_data)[:200]}",
            None,
            "invalid_response",
            retryable=False,
        )
