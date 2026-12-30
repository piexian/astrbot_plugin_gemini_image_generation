"""图片获取、过滤和转换模块"""

from __future__ import annotations

import asyncio
import base64
import html
import inspect
import re
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING

import aiohttp
from astrbot.api import logger
from astrbot.api.message_components import At, Image, Reply

from .reference_image import host_matches_domain
from .tl_utils import AvatarManager, encode_file_to_base64
from .tl_utils import is_valid_base64_image_str as util_is_valid_base64_image_str

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent

    from .tl_api import APIClient


def _is_existing_file(value: str) -> bool:
    """判断路径是否指向现有文件。"""
    try:
        return Path(value).is_file()
    except (OSError, ValueError):
        return False


class ImageHandler:
    """图片获取、过滤和转换处理器"""

    def __init__(
        self,
        api_client: APIClient | None = None,
        max_reference_images: int = 6,
        log_debug_fn=None,
    ):
        """
        Args:
            api_client: API 客户端实例（用于图片转换）
            max_reference_images: 最大参考图片数量
            log_debug_fn: 可选的日志函数
        """
        self.api_client = api_client
        self.max_reference_images = max_reference_images
        self.avatar_manager = AvatarManager()
        self._log_debug = log_debug_fn or logger.debug

    def update_config(
        self,
        api_client: APIClient | None = None,
        max_reference_images: int | None = None,
    ):
        """更新配置"""
        if api_client is not None:
            self.api_client = api_client
        if max_reference_images is not None:
            self.max_reference_images = max_reference_images

    @staticmethod
    def is_valid_base64_image_str(value: str) -> bool:
        """委托统一的工具方法判断 base64 图像有效性"""
        return util_is_valid_base64_image_str(value)

    def filter_valid_reference_images(
        self, images: list[str] | None, source: str
    ) -> list[str]:
        """
        过滤出合法的参考图像。

        支持的格式：
        - http(s):// URL 或 file:// URI（由 tl_api 统一转换）
        - data:image/xxx;base64,... 格式
        - 纯 base64 字符串（需通过魔数校验为图片）

        NapCat 等平台的图片 file_id（例如 D127D0...jpg）会在这里被过滤掉，
        避免传给 Gemini 导致 Base64 解码错误。
        """
        if not images:
            return []

        valid: list[str] = []
        for img in images:
            if not isinstance(img, str) or not img:
                self._log_debug(f"跳过非字符串参考图像({source}): {type(img)}")
                continue

            cleaned = img.strip()

            cleaned_lower = cleaned.lower()

            # URL/file URI 形式的图片，交给 tl_api 统一归一化处理
            if cleaned_lower.startswith(("http://", "https://", "file://")):
                valid.append(cleaned)
                self._log_debug(f"保留 URI 参考图像({source}): {cleaned[:64]}...")
                continue

            if self.is_valid_base64_image_str(cleaned):
                valid.append(cleaned)
            elif cleaned.lower().startswith("data:image/") and ";base64," in cleaned:
                valid.append(cleaned)
            else:
                self._log_debug(f"跳过非支持格式参考图像({source}): {cleaned[:64]}...")

        return valid

    async def download_qq_image(
        self,
        url: str,
        event: AstrMessageEvent | None = None,
        *,
        adapter_only: bool = False,
    ) -> str | None:
        """对QQ图床/nt.qq.com做特殊处理，优先通过适配器取二进制，失败再走HTTP"""
        try:
            parsed = urllib.parse.urlparse(url)

            # 优先使用适配器API拉取原始图片，避免直链失效
            try:

                async def _call_get_image(client, **kwargs):
                    # 兼容 client.api.call_action 和 client.call_action 两种写法
                    if hasattr(client, "api") and hasattr(client.api, "call_action"):
                        return await client.api.call_action("get_image", **kwargs)
                    if hasattr(client, "call_action"):
                        return await client.call_action("get_image", **kwargs)
                    return None

                bot_client = getattr(event, "bot", None) if event else None

                if bot_client:
                    # 先尝试完整URL
                    resp = await _call_get_image(bot_client, file=url)
                    if isinstance(resp, dict):
                        if resp.get("base64"):
                            return resp["base64"]
                        if resp.get("url"):
                            return resp["url"]
                        if resp.get("file") and Path(resp["file"]).exists():
                            if adapter_only:
                                return resp["file"]
                            mime_guess = f"image/{Path(resp['file']).suffix.lstrip('.') or 'png'}"
                            data = encode_file_to_base64(resp["file"])
                            return f"data:{mime_guess};base64,{data}"

                    file_id = None
                    qs = urllib.parse.parse_qs(parsed.query or "")
                    if "fileid" in qs and qs["fileid"]:
                        file_id = qs["fileid"][0]
                    if not file_id:
                        file_id = parsed.path.rsplit("/", 1)[-1]

                    if file_id:
                        resp = await _call_get_image(
                            bot_client, file_id=file_id, file=file_id
                        )
                        if isinstance(resp, dict):
                            if resp.get("base64"):
                                return resp["base64"]
                            if resp.get("url"):
                                return resp["url"]
                            if resp.get("file") and Path(resp["file"]).exists():
                                if adapter_only:
                                    return resp["file"]
                                mime_guess = f"image/{Path(resp['file']).suffix.lstrip('.') or 'png'}"
                                data = encode_file_to_base64(resp["file"])
                                return f"data:{mime_guess};base64,{data}"

            except Exception as e:
                logger.debug(f"适配器获取 nt.qq/qpic 图片失败，回退HTTP: {e}")
            if adapter_only:
                return None
            headers = {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/139.0.0.0 Safari/537.36 Edg/139.0.0.0"
                ),
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                "Connection": "keep-alive",
            }
            if parsed.netloc:
                headers["Referer"] = f"{parsed.scheme}://{parsed.netloc}"
            qq_host = parsed.hostname or ""
            if host_matches_domain(qq_host, "qpic.cn"):
                headers["Referer"] = "https://qun.qq.com"
            if host_matches_domain(qq_host, "nt.qq.com"):
                headers["Referer"] = "https://qun.qq.com"
                headers["Origin"] = "https://qun.qq.com"

            timeout = aiohttp.ClientTimeout(total=12, connect=5)

            async def _http_fetch(target_url: str) -> str | None:
                try:
                    async with aiohttp.ClientSession(
                        headers=headers, trust_env=True
                    ) as session:
                        async with session.get(target_url, timeout=timeout) as resp:
                            if resp.status != 200:
                                logger.warning(
                                    f"QQ图片下载失败: HTTP {resp.status} {resp.reason} | {target_url[:80]}"
                                )
                                return None
                            data = await resp.read()
                            if not data:
                                logger.warning(f"QQ图片为空: {target_url[:80]}")
                                return None
                            mime = resp.headers.get("Content-Type", "image/jpeg")
                            if ";" in mime:
                                mime = mime.split(";", 1)[0]
                            base64_data = base64.b64encode(data).decode("utf-8")
                            return f"data:{mime};base64,{base64_data}"
                except Exception as e:
                    logger.warning(f"QQ图片下载异常: {e} | {target_url[:80]}")
                    return None

            # 先 https，失败再试 http
            data_url = await _http_fetch(url)
            if not data_url and url.startswith("https://"):
                data_url = await _http_fetch("http://" + url[len("https://") :])
            return data_url
        except Exception as e:
            logger.warning(f"QQ图片下载异常: {e} | {url[:80]}")
            return None

    async def fetch_message_payload(
        self, event: AstrMessageEvent, message_id
    ) -> dict | None:
        """仅在 aiocqhttp 同会话中补取被引用消息。"""
        try:
            platform_name = event.get_platform_name()
        except Exception:
            platform_name = None
        if not platform_name:
            platform_name = getattr(getattr(event, "platform_meta", None), "name", None)
        if platform_name != "aiocqhttp" or not message_id:
            return None

        bot = getattr(event, "bot", None)
        call_action = getattr(getattr(bot, "api", None), "call_action", None)
        if not callable(call_action):
            call_action = getattr(bot, "call_action", None)
        if not callable(call_action):
            return None

        try:
            normalized_message_id = int(str(message_id).strip())
        except (TypeError, ValueError):
            normalized_message_id = message_id
        try:
            action_call = call_action("get_msg", message_id=normalized_message_id)
            if inspect.isawaitable(action_call):
                response = await asyncio.wait_for(action_call, timeout=5.0)
            else:
                response = action_call
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError as e:
            logger.debug(f"获取引用消息超时: {e!r}")
            return None
        except Exception as e:
            logger.debug(f"获取引用消息失败: {e!r}")
            return None

        if not isinstance(response, dict):
            return None
        payload = response.get("data", response)
        if not isinstance(payload, dict):
            return None

        try:
            current_group_id = event.get_group_id()
        except Exception:
            current_group_id = None
        if not current_group_id:
            current_group_id = getattr(event.message_obj, "group_id", None)
        has_current_group = current_group_id is not None and str(current_group_id) != ""
        reply_group_id = payload.get("group_id")
        has_reply_group = reply_group_id is not None and str(reply_group_id) != ""
        message_type = payload.get("message_type")
        if has_current_group:
            if message_type == "private" or (
                has_reply_group and str(reply_group_id) != str(current_group_id)
            ):
                logger.debug("引用消息与当前群聊不匹配，忽略 get_msg 结果")
                return None
        elif message_type == "group" or has_reply_group:
            logger.debug("私聊事件收到群聊引用消息，忽略 get_msg 结果")
            return None
        else:
            try:
                current_sender_id = event.get_sender_id()
            except Exception:
                current_sender_id = None
            message_sender = getattr(event.message_obj, "sender", None)
            if current_sender_id is None or str(current_sender_id) == "":
                current_sender_id = getattr(message_sender, "user_id", None)

            try:
                current_self_id = event.get_self_id()
            except Exception:
                current_self_id = None
            if current_self_id is None or str(current_self_id) == "":
                current_self_id = getattr(event.message_obj, "self_id", None)

            current_user_ids = {
                str(user_id)
                for user_id in (current_sender_id, current_self_id)
                if user_id is not None and str(user_id) != ""
            }
            reply_sender = payload.get("sender")
            if isinstance(reply_sender, dict):
                reply_sender_id = reply_sender.get("user_id")
            else:
                reply_sender_id = getattr(reply_sender, "user_id", None)
            reply_user_ids = (payload.get("user_id"), reply_sender_id)
            if any(
                user_id is not None
                and str(user_id) != ""
                and str(user_id) not in current_user_ids
                for user_id in reply_user_ids
            ):
                logger.debug("引用消息用户与当前私聊双方不匹配，忽略 get_msg 结果")
                return None
        return payload

    @staticmethod
    def parse_cq_images(text: str) -> list[dict]:
        images: list[dict] = []
        for match in re.finditer(r"\[CQ:image([^\]]*)\]", text):
            data: dict = {}
            for item in match.group(1).split(","):
                key, separator, value = item.partition("=")
                if not separator or key not in {"url", "file"}:
                    continue
                data[key] = html.unescape(value)
            if data.get("url") or data.get("file"):
                images.append(data)
        return images

    @staticmethod
    def extract_message_images(payload: dict) -> list[dict]:
        message = payload.get("message")
        images: list[dict] = []
        if isinstance(message, list):
            for segment in message:
                if not isinstance(segment, dict) or segment.get("type") != "image":
                    continue
                data = segment.get("data")
                if isinstance(data, dict) and (data.get("url") or data.get("file")):
                    images.append(data)
        elif isinstance(message, str):
            images.extend(ImageHandler.parse_cq_images(message))
        if not images:
            raw_message = payload.get("raw_message")
            if isinstance(raw_message, str):
                images.extend(ImageHandler.parse_cq_images(raw_message))
        return images

    async def _convert_image_source(
        self, event: AstrMessageEvent, img_source: str, origin: str
    ) -> str | None:
        """组件转换失败时，按图片来源提取参考图。"""
        source = img_source.strip()
        if not source:
            return None
        if self.is_valid_base64_image_str(source):
            return source.split(";base64,", 1)[-1]

        try:
            host = urllib.parse.urlparse(source).hostname
        except ValueError:
            host = None

        if host_matches_domain(host, "qpic.cn") or host_matches_domain(
            host, "nt.qq.com"
        ):
            qq_data = await self.download_qq_image(source, event=event)
            if qq_data:
                return qq_data.split(";base64,", 1)[-1]
            logger.warning("QQ 图片直链处理失败，尝试通用流程")

        if not self.api_client:
            logger.warning("API 客户端未初始化，无法转换图片为 base64")
            return None
        try:
            _, base64_data = await self.api_client._normalize_reference_image_input(
                source, image_input_mode="force_base64"
            )
        except Exception as e:
            logger.warning(f"转换图片为 base64 失败({origin}): {e!r}")
            return None
        if not base64_data:
            logger.debug(f"跳过无法识别的图片源({origin})")
            return None
        return base64_data

    async def fetch_image_payload(self, event: AstrMessageEvent, file) -> dict | None:
        """通过平台 get_image 恢复引用中的裸文件 ID。"""
        file_source = str(file)
        if file_source.lower().startswith(("http://", "https://")) or _is_existing_file(
            file_source
        ):
            return None

        try:
            platform_name = event.get_platform_name()
        except Exception:
            platform_name = None
        if not platform_name:
            platform_name = getattr(getattr(event, "platform_meta", None), "name", None)
        if platform_name != "aiocqhttp":
            return None

        bot = getattr(event, "bot", None)
        call_action = getattr(getattr(bot, "api", None), "call_action", None)
        if not callable(call_action):
            call_action = getattr(bot, "call_action", None)
        if not callable(call_action):
            return None

        try:
            action_call = call_action("get_image", file=file_source)
            if inspect.isawaitable(action_call):
                response = await asyncio.wait_for(action_call, timeout=5.0)
            else:
                response = action_call
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError as e:
            logger.debug(f"恢复引用图片超时: {e!r}")
            return None
        except Exception as e:
            logger.debug(f"恢复引用图片失败: {e!r}")
            return None

        if not isinstance(response, dict):
            return None
        image_payload = response.get("data", response)
        if not isinstance(image_payload, dict):
            return None
        return image_payload

    async def _convert_context_candidate(
        self, event: AstrMessageEvent, data: dict
    ) -> str | None:
        """按 URL、文件及平台恢复结果依次转换上下文图片。"""
        if not isinstance(data, dict):
            return None

        url = data.get("url")
        if url:
            converted = await self._convert_image_source(event, str(url), "上下文消息")
            if converted:
                return converted

        file = data.get("file")
        if not file:
            return None

        image_payload = await self.fetch_image_payload(event, file)
        if image_payload:
            base64_data = image_payload.get("base64")
            if isinstance(base64_data, str) and self.is_valid_base64_image_str(
                base64_data
            ):
                return base64_data.split(";base64,", 1)[-1]

            recovered_url = image_payload.get("url")
            if recovered_url:
                converted = await self._convert_image_source(
                    event, str(recovered_url), "上下文消息"
                )
                if converted:
                    return converted

            local_file = image_payload.get("file")
            if local_file and _is_existing_file(str(local_file)):
                converted = await self._convert_image_source(
                    event, str(local_file), "上下文消息"
                )
                if converted:
                    return converted

        return await self._convert_image_source(event, str(file), "上下文消息")

    async def resolve_context_image(
        self,
        event: AstrMessageEvent,
        *,
        image_data=None,
        message_id=None,
        index: int = 1,
    ) -> str | None:
        """从指定图片或引用消息中解析一项上下文图片。"""
        if index < 1:
            return None

        if image_data:
            converted = await self._convert_context_candidate(event, image_data)
            if converted:
                return converted

        if not message_id:
            return None
        payload = await self.fetch_message_payload(event, message_id)
        if not payload:
            return None
        images = self.extract_message_images(payload)
        if index > len(images):
            return None
        return await self._convert_context_candidate(event, images[index - 1])

    async def fetch_images_from_event(
        self, event: AstrMessageEvent, include_at_avatars: bool = False
    ) -> tuple[list[str], list[str]]:
        """从当前消息和引用中提取图片，按需用头像补足剩余名额。"""
        message_images: list[str] = []
        avatar_images: list[str] = []
        seen_sources: set[str] = set()
        seen_users: set[str] = set()
        max_images = self.max_reference_images

        if not hasattr(event, "message_obj") or not event.message_obj:
            return message_images, avatar_images

        try:
            message_chain = event.get_messages()
        except Exception:
            message_chain = getattr(event.message_obj, "message", []) or []

        if not message_chain:
            return message_images, avatar_images

        self_id = None
        try:
            self_id = str(event.get_self_id())
        except Exception:
            try:
                self_id = str(getattr(event.message_obj, "self_id", None))
            except Exception:
                self_id = None

        def _is_auto_at(comp: At) -> bool:
            """区分自动@，兼容多种属性命名"""
            flags = [
                getattr(comp, "is_auto", None),
                getattr(comp, "auto", None),
                getattr(comp, "auto_at", None),
                getattr(comp, "autoAt", None),
            ]
            for flag in flags:
                if isinstance(flag, str):
                    flag_val = flag.lower() in {"true", "1", "yes", "y"}
                else:
                    flag_val = bool(flag)
                if flag_val:
                    return True
            return False

        async def handle_image_component(component: Image, origin: str):
            if len(message_images) >= max_images:
                return

            img_source = getattr(component, "url", None) or getattr(
                component, "file", None
            )
            if not img_source:
                return
            if img_source in seen_sources:
                self._log_debug(f"跳过重复图片源({origin}): {str(img_source)[:120]}")
                return
            seen_sources.add(img_source)

            # 优先使用组件自带的转换能力，避免依赖被截断的直链。
            if hasattr(component, "convert_to_base64"):
                try:
                    raw_b64 = await component.convert_to_base64()
                    if raw_b64 and self.is_valid_base64_image_str(raw_b64):
                        message_images.append(raw_b64)
                        self._log_debug(
                            f"直接从消息组件转换图片 (当前: {len(message_images)}/{max_images})"
                        )
                        return
                    if raw_b64:
                        self._log_debug(
                            f"组件转换结果未通过校验，尝试通用流程({origin})"
                        )
                except Exception as e:
                    logger.debug(f"组件 convert_to_base64 异常，回退通用流程: {e}")

            ref_img = await self._convert_image_source(event, str(img_source), origin)
            if ref_img:
                message_images.append(ref_img)
                self._log_debug(
                    f"从{origin}提取图片 (当前: {len(message_images)}/{max_images})"
                )

        async def handle_at_component(component: At, origin: str):
            if not include_at_avatars:
                return

            if _is_auto_at(component):
                self._log_debug(f"跳过自动@用户（{origin}）")
                return

            user_id = getattr(component, "qq", None) or getattr(
                component, "user_id", None
            )
            if not user_id:
                return

            user_id = str(user_id)
            if self_id and user_id == self_id:
                return
            if user_id in seen_users:
                return

            avatar_b64 = await self.avatar_manager.get_avatar(
                user_id, f"at_{user_id}", event=event
            )
            if avatar_b64:
                avatar_images.append(avatar_b64)
                seen_users.add(user_id)
                self._log_debug(f"✓ 获取@用户头像({origin}): {user_id}")
            else:
                self._log_debug(f"✗ 获取@用户头像失败({origin}): {user_id}")

        async def recover_reply_file(file) -> bool:
            """通过平台 get_image 恢复引用中的裸文件 ID。"""
            if len(message_images) >= max_images:
                return False

            image_payload = await self.fetch_image_payload(event, file)
            if not image_payload:
                return False

            base64_data = image_payload.get("base64")
            if (
                isinstance(base64_data, str)
                and self.is_valid_base64_image_str(base64_data)
                and base64_data not in seen_sources
            ):
                seen_sources.add(base64_data)
                message_images.append(base64_data.split(";base64,", 1)[-1])
                return True

            url = image_payload.get("url")
            if url:
                before_url = len(message_images)
                await handle_image_component(Image(file=None, url=str(url)), "引用消息")
                if len(message_images) > before_url:
                    return True

            local_file = image_payload.get("file")
            if local_file and _is_existing_file(str(local_file)):
                before_file = len(message_images)
                await handle_image_component(Image(file=str(local_file)), "引用消息")
                if len(message_images) > before_file:
                    return True
            return False

        # 当前消息体处理
        for component in message_chain:
            try:
                if isinstance(component, Image):
                    await handle_image_component(component, "当前消息")
                elif isinstance(component, At):
                    await handle_at_component(component, "当前消息")
                elif isinstance(component, Reply):
                    before = len(message_images)
                    for reply_comp in getattr(component, "chain", None) or []:
                        if isinstance(reply_comp, Image):
                            await handle_image_component(reply_comp, "引用消息")
                        elif isinstance(reply_comp, At):
                            await handle_at_component(reply_comp, "引用消息")
                    if (
                        len(message_images) == before
                        and len(message_images) < max_images
                    ):
                        payload = await self.fetch_message_payload(
                            event, getattr(component, "id", None)
                        )
                        if payload:
                            for image_data in self.extract_message_images(payload):
                                url = image_data.get("url")
                                file = image_data.get("file")
                                if url:
                                    before_url = len(message_images)
                                    await handle_image_component(
                                        Image(file=None, url=str(url)), "引用消息"
                                    )
                                    if len(message_images) > before_url:
                                        continue
                                if file:
                                    if await recover_reply_file(file):
                                        continue
                                    await handle_image_component(
                                        Image(file=str(file)), "引用消息"
                                    )
            except Exception as e:
                logger.warning(f"处理消息组件异常: {e}")

        # 如果需要头像但没有@，尝试回退到发送者头像
        if include_at_avatars and not avatar_images:
            try:
                sender_id = None
                if hasattr(event, "message_obj") and hasattr(
                    event.message_obj, "sender"
                ):
                    sender = event.message_obj.sender
                    sender_id = getattr(sender, "user_id", None) or getattr(
                        sender, "userId", None
                    )
                if sender_id and str(sender_id) not in seen_users:
                    sender_id = str(sender_id)
                    avatar_b64 = await self.avatar_manager.get_avatar(
                        sender_id, f"sender_{sender_id}", event=event
                    )
                    if avatar_b64:
                        avatar_images.append(avatar_b64)
                        seen_users.add(sender_id)
                        self._log_debug(f"✓ 回退获取发送者头像: {sender_id}")
            except Exception as e:
                logger.debug(f"回退获取发送者头像失败: {e}")

        # 截断数量，优先保留消息图片，再补充头像
        if len(message_images) > max_images:
            message_images = message_images[:max_images]
        remaining_slots = max(max_images - len(message_images), 0)
        if len(avatar_images) > remaining_slots:
            avatar_images = avatar_images[:remaining_slots]

        if message_images or avatar_images:
            logger.info(
                f"已收集图片: 消息 {len(message_images)} 张，头像 {len(avatar_images)} 张"
            )
        else:
            logger.info("未收集到有效参考图片，若需参考图可直接发送图片或检查网络权限")

        return message_images, avatar_images

    @staticmethod
    def clean_text_content(text: str) -> str:
        """清理文本内容，移除 markdown 图片链接等不可发送的内容"""
        if not text:
            return text

        text = re.sub(r"!\[.*?\]\(.*?\)", "", text)
        text = text.strip()

        return text
