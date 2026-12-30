"""AstrBot 插件页 Web API 的薄适配层。"""

from __future__ import annotations

import asyncio
import json
import math
import mimetypes
import re
import secrets
import time
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlsplit

from astrbot.api import logger
from astrbot.api.web import (
    error_response,
    file_response,
    json_response,
    request,
    stream_response,
)

from .core.errors import redact_artifact_reference, redact_url
from .generation_tracker import GenerationTracker, without_session_origin
from .prompt_templates import TemplateValidationError
from .reference_library import ReferenceLibraryError
from .studio_parameters import clean_browser_preferences
from .web_studio_service import StudioServiceError, WebStudioService

PLUGIN_NAME = "astrbot_plugin_gemini_image_generation"
WEBUI_PREFIX = f"/{PLUGIN_NAME}/webui"
_SAFE_FILE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")


def _served_filename(path_name: str, download: bool) -> str | None:
    # SVG 一律按附件返回：直接导航不渲染内嵌脚本，面板 <img> 子资源不受影响
    return path_name if download or path_name.lower().endswith(".svg") else None


_JSON_MAX_BYTES = 2 * 1024 * 1024
_PREFERENCES_COOKIE = "gemini_studio_browser"
_BROWSER_ID = re.compile(r"^[0-9a-f]{32}$")

_PANEL_ONLY_METHODS = {
    "/providers": frozenset({"GET", "POST"}),
    "/providers/models": frozenset({"POST"}),
    "/vision-providers": frozenset({"GET"}),
    "/history/delete": frozenset({"POST"}),
    "/history/rearchive": frozenset({"POST"}),
    "/limits": frozenset({"GET", "POST"}),
    "/sessions": frozenset({"GET"}),
    "/upload": frozenset({"POST"}),
    "/preferences": frozenset({"POST"}),
    "/templates": frozenset({"GET", "POST"}),
    "/templates/import": frozenset({"POST"}),
    "/templates/export": frozenset({"GET"}),
    "/templates/hub": frozenset({"GET", "POST"}),
    "/templates/hub/sync": frozenset({"POST"}),
    "/templates/hub/import": frozenset({"POST"}),
    "/templates/hub/key": frozenset({"GET", "POST", "DELETE"}),
    "/templates/hub/mine": frozenset({"GET"}),
    "/templates/hub/tags": frozenset({"GET"}),
    "/references": frozenset({"GET", "POST"}),
    "/references/delete": frozenset({"POST"}),
    "/keywords": frozenset({"GET", "POST"}),
    "/keywords/preview": frozenset({"POST"}),
    "/keywords/files": frozenset({"GET", "POST"}),
    "/keywords/files/delete": frozenset({"POST"}),
}


@contextmanager
def _bounded_request(maximum: int):
    headers = getattr(request, "headers", {})
    try:
        content_length = int(headers.get("content-length", 0))
    except (TypeError, ValueError):
        content_length = 0
    if content_length > maximum:
        raise StudioServiceError("请求体超过大小限制", status_code=413)
    # PluginRequest 的公共 files/json 会先完整解析；在 ASGI 接收层截断，
    # MultiPartException 让 Starlette 同时关闭已经创建的上传临时文件。
    raw_request = getattr(request, "_request", None)
    if raw_request is None:
        yield
        return
    if len(getattr(raw_request, "_body", b"")) > maximum:
        raise StudioServiceError("请求体超过大小限制", status_code=413)
    receive = getattr(raw_request, "_receive", None)
    if receive is None:
        yield
        return
    from starlette.formparsers import MultiPartException

    received = 0
    exceeded = False

    async def bounded_receive():
        nonlocal received, exceeded
        message = await receive()
        received += len(message.get("body", b""))
        if received > maximum:
            exceeded = True
            raise MultiPartException("请求体超过大小限制")
        return message

    raw_request._receive = bounded_receive
    try:
        yield
    finally:
        raw_request._receive = receive
        if exceeded:
            raise StudioServiceError("请求体超过大小限制", status_code=413)


def _valid_json_value(value: Any, depth: int = 0) -> bool:
    if depth > 32:
        return False
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_valid_json_value(item, depth + 1) for item in value.values())
    if isinstance(value, (list, tuple)):
        return all(_valid_json_value(item, depth + 1) for item in value)
    return True


def _redact_source_url(value: Any) -> str:
    """保留非认证 query；异常 URL 回退为完全移除 query。"""
    text = str(value)
    try:
        return redact_artifact_reference(text)
    except ValueError:
        return redact_url(text)


def _redact_source_urls(value: Any) -> Any:
    value = without_session_origin(value)
    if isinstance(value, dict):
        return {
            key: (
                [_redact_source_url(item) for item in item_value]
                if key == "source_urls" and isinstance(item_value, list)
                else _redact_source_urls(item_value)
            )
            for key, item_value in value.items()
            if key != "source_images"
        }
    if isinstance(value, list):
        return [_redact_source_urls(item) for item in value]
    return value


def _is_truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true"}


class WebStudioAPI:
    """将 tracker/service 映射为 AstrBot 标准信封和流式响应。"""

    ROUTES = (
        ("/jobs", "jobs", ["GET"], "WebUI 生成任务快照"),
        ("/jobs/stream", "jobs_stream", ["GET"], "WebUI 生成任务事件流"),
        ("/history", "history", ["GET"], "WebUI 生成历史"),
        ("/history/<job_id>", "history_detail", ["GET"], "WebUI 历史详情"),
        ("/history/delete", "delete_history", ["POST"], "删除生成历史"),
        ("/history/rearchive", "rearchive_history", ["POST"], "重新归档公网图片"),
        ("/image/<name>", "image", ["GET"], "读取 gallery 图片，未命中回退参考图库"),
        (
            "/image_b64/<name>",
            "image_b64",
            ["GET"],
            "读取 gallery 图片字节，未命中回退参考图库",
        ),
        ("/capabilities", "capabilities", ["GET"], "WebUI 供应商能力"),
        ("/preferences", "preferences", ["GET", "POST"], "WebUI 浏览器参数记忆"),
        ("/generate", "generate", ["POST"], "WebUI 发起生成"),
        ("/upload", "upload", ["POST"], "WebUI 上传参考图"),
        ("/limits", "limits", ["GET", "POST"], "WebUI 限流配置"),
        ("/providers", "providers", ["GET", "POST"], "WebUI 供应商配置"),
        ("/vision-providers", "vision_providers", ["GET"], "本体视觉检测提供商配置"),
        ("/providers/models", "provider_models", ["POST"], "拉取供应商模型目录"),
        ("/sessions", "sessions", ["GET"], "WebUI 已有 UMO 会话"),
        ("/templates", "templates", ["GET", "POST"], "WebUI 提示词模板"),
        ("/templates/import", "templates_import", ["POST"], "WebUI 导入模板包"),
        ("/templates/export", "templates_export", ["GET"], "WebUI 导出模板包"),
        ("/templates/asset", "template_asset", ["POST"], "WebUI 保存模板预览图"),
        ("/template_asset/<name>", "template_asset_file", ["GET"], "读取模板预览图"),
        (
            "/templates/hub",
            "templates_hub",
            ["GET", "POST"],
            "WebUI 在线模板检索与上传",
        ),
        ("/templates/hub/mine", "templates_hub_mine", ["GET"], "WebUI 我的在线模板"),
        ("/templates/hub/tags", "templates_hub_tags", ["GET"], "WebUI 在线模板标签"),
        ("/templates/hub/sync", "templates_hub_sync", ["POST"], "WebUI 在线模板同步"),
        (
            "/templates/hub/import",
            "templates_hub_import",
            ["POST"],
            "WebUI 导入在线模板",
        ),
        (
            "/templates/hub/key",
            "templates_hub_key",
            ["GET", "POST", "DELETE"],
            "WebUI 在线模板密钥",
        ),
        ("/references", "references", ["GET", "POST"], "WebUI 永久参考图库"),
        (
            "/references/delete",
            "references_delete",
            ["POST"],
            "WebUI 删除参考图",
        ),
        (
            "/references/image_b64/<name>",
            "references_image_b64",
            ["GET"],
            "读取参考图库图片字节",
        ),
        (
            "/references/image/<name>",
            "references_image",
            ["GET"],
            "读取参考图库图片",
        ),
        (
            "/keywords",
            "keywords",
            ["GET", "POST"],
            "WebUI 关键词触发配置",
        ),
        (
            "/keywords/preview",
            "keywords_preview",
            ["POST"],
            "WebUI 关键词触发预演",
        ),
        (
            "/keywords/files",
            "keywords_files",
            ["GET", "POST"],
            "WebUI 关键词绑定文件",
        ),
        (
            "/keywords/files/delete",
            "keywords_files_delete",
            ["POST"],
            "WebUI 关键词绑定文件删除",
        ),
    )

    def __init__(
        self,
        tracker: GenerationTracker,
        service: WebStudioService,
        *,
        limits_service: Any = None,
        keyword_service: Any = None,
        providers_service: Any = None,
        templates_service: Any = None,
        is_closed: Callable[[], bool] | None = None,
    ) -> None:
        self.tracker = tracker
        self.service = service
        self.limits_service = limits_service
        self.keyword_service = keyword_service
        self.providers_service = providers_service
        self.templates_service = templates_service
        self._web_closed = False
        self._is_closed = is_closed or (lambda: self._web_closed)
        self._registered_entries: list[tuple[Any, ...]] = []
        self._upload_request_lock = asyncio.Lock()

    def _guarded(self, handler: Callable, suffix: str) -> Callable:
        async def call(*args, **kwargs):
            started = time.monotonic()
            response = None
            try:
                if denied := self._access_guard(suffix):
                    response = denied
                    return response
                response = await handler(*args, **kwargs)
                return response
            finally:
                logger.debug(
                    "[WebUI] %s %s status=%s elapsed=%.1fms",
                    request.method,
                    getattr(request, "path", ""),
                    getattr(response, "status_code", None),
                    (time.monotonic() - started) * 1000,
                )

        return call

    @staticmethod
    def _access_guard(suffix: str):
        username = str(getattr(request, "username", "") or "")
        if not username:
            logger.info(
                "[WebUI] 拒绝未登录请求: %s %s",
                request.method,
                getattr(request, "path", ""),
            )
            return error_response("请登录 AstrBot Dashboard 后操作", status_code=403)
        if username.startswith("api_key:") and request.method.upper() in (
            _PANEL_ONLY_METHODS.get(suffix) or ()
        ):
            logger.info(
                "[WebUI] 拒绝 API Key 面板操作: %s %s",
                request.method,
                getattr(request, "path", ""),
            )
            return error_response("API Key 无权执行此操作", status_code=403)
        if request.method.upper() == "POST":
            headers = request.headers
            origin = headers.get("Origin")
            if origin:
                origin_host = urlsplit(origin).netloc
                if (
                    not origin_host
                    or origin_host.lower() != headers.get("Host", "").lower()
                ):
                    logger.info(
                        "[WebUI] 拒绝跨站来源: %s %s origin=%s host=%s",
                        request.method,
                        getattr(request, "path", ""),
                        origin,
                        headers.get("Host", ""),
                    )
                    return error_response("跨站请求来源不一致", status_code=403)
            if headers.get("Sec-Fetch-Site", "").strip().lower() == "cross-site":
                logger.info(
                    "[WebUI] 拒绝跨站请求头: %s %s sec_fetch_site=%s",
                    request.method,
                    getattr(request, "path", ""),
                    headers.get("Sec-Fetch-Site", ""),
                )
                return error_response("拒绝跨站请求", status_code=403)
        # 单用户面板可操作全部记录；历史读取对宿主已鉴权的面板与 API Key 开放。
        return None

    def register(self, context: Any) -> list[tuple[Any, ...]]:
        entries = []
        registered = getattr(context, "registered_web_apis", [])
        for suffix, method_name, methods, description in self.ROUTES:
            route = f"{WEBUI_PREFIX}{suffix}"
            handler = self._guarded(getattr(self, method_name), suffix)
            context.register_web_api(route, handler, methods, description)
            entry = next(
                (
                    candidate
                    for candidate in registered
                    if candidate[0] == route
                    and candidate[1] == handler
                    and candidate[2] == methods
                ),
                None,
            )
            if entry is not None:
                entries.append(entry)
        self._registered_entries = entries
        return list(entries)

    def unregister(
        self,
        context: Any,
        entries: list[tuple[Any, ...]] | None = None,
    ) -> None:
        self._web_closed = True
        registered = getattr(context, "registered_web_apis", None)
        if not isinstance(registered, list):
            return
        targets = entries if entries is not None else self._registered_entries
        target_ids = {id(entry) for entry in targets}
        registered[:] = [entry for entry in registered if id(entry) not in target_ids]
        self._registered_entries = []

    def _closed_response(self):
        if self._is_closed() or self._web_closed:
            return error_response("插件正在卸载或已关闭", status_code=503)
        return None

    @staticmethod
    def _ok(data: Any, *, status_code: int = 200):
        return json_response({"status": "ok", "data": data}, status_code=status_code)

    @staticmethod
    def _service_error(exc: StudioServiceError):
        return error_response(
            exc.message,
            status_code=exc.status_code,
            data=exc.data,
        )

    def _limits_guard(self):
        if closed := self._closed_response():
            return closed
        # 身份、授权与 CSRF 由注册时的统一守卫处理。
        if not getattr(request, "username", None):
            logger.info(
                "[WebUI] 拒绝未登录限流请求: %s %s",
                request.method,
                getattr(request, "path", ""),
            )
            return error_response("请登录 AstrBot Dashboard 后操作", status_code=403)
        if self.limits_service is None:
            return error_response("限流管理服务不可用", status_code=503)
        return None

    async def limits(self):
        if denied := self._limits_guard():
            return denied
        try:
            if request.method == "POST":
                payload = await self._json_body()
                if payload is None:
                    return error_response(
                        "请求体必须是有效的 JSON 对象", status_code=400
                    )
                result = await self.limits_service.save_limits(payload)
            else:
                result = await self.limits_service.load_limits()
            return self._ok(result)
        except StudioServiceError as exc:
            return self._service_error(exc)
        except Exception:
            logger.error("[限流] 配置管理请求失败", exc_info=True)
            return error_response("限流配置暂时不可用", status_code=500)

    def _keywords_guard(self):
        if closed := self._closed_response():
            return closed
        if not getattr(request, "username", None):
            logger.info(
                "[WebUI] 拒绝未登录关键词配置请求: %s %s",
                request.method,
                getattr(request, "path", ""),
            )
            return error_response("请登录 AstrBot Dashboard 后操作", status_code=403)
        if self.keyword_service is None:
            return error_response("关键词配置服务不可用", status_code=503)
        return None

    async def keywords(self):
        if denied := self._keywords_guard():
            return denied
        try:
            if request.method == "POST":
                payload = await self._json_body()
                if payload is None:
                    return error_response(
                        "请求体必须是有效的 JSON 对象", status_code=400
                    )
                result = await self.keyword_service.save_keywords(payload)
            else:
                result = self.keyword_service.get_keywords()
            return self._ok(result)
        except StudioServiceError as exc:
            return self._service_error(exc)
        except Exception:
            logger.error("[关键词] 配置管理请求失败", exc_info=True)
            return error_response("关键词配置暂时不可用", status_code=500)

    async def keywords_preview(self):
        if denied := self._keywords_guard():
            return denied
        try:
            payload = await self._json_body()
            if payload is None or not isinstance(payload.get("text"), str):
                return error_response("预演请求必须包含 text", status_code=400)
            manual_count = payload.get("manual_count", 0)
            if isinstance(manual_count, bool) or not isinstance(manual_count, int):
                manual_count = 0
            return self._ok(self.keyword_service.preview(payload["text"], manual_count))
        except StudioServiceError as exc:
            return self._service_error(exc)
        except Exception:
            logger.error("[关键词] 预演请求失败", exc_info=True)
            return error_response("关键词预演暂时不可用", status_code=500)

    async def keywords_files(self):
        if denied := self._keywords_guard():
            return denied
        try:
            if request.method == "POST":
                config = getattr(self.service, "config", None)
                maximum = (
                    min(
                        max(int(getattr(config, "webui_upload_max_mb", 20)), 1) * 4, 200
                    )
                    * 1024
                    * 1024
                    + 65536
                )
                with _bounded_request(maximum):
                    uploaded = await request.files()
                files = []
                for key in uploaded.keys():
                    files.extend(uploaded.getlist(key))
                if not files:
                    return error_response("未收到上传文件", status_code=400)
                upload = files[0]
                data = await upload.read()
                result = await self.keyword_service.save_file(upload.filename, data)
                return self._ok(result, status_code=201)
            return self._ok(self.keyword_service.list_files())
        except StudioServiceError as exc:
            return self._service_error(exc)
        except Exception:
            logger.error("[关键词] 绑定文件请求失败", exc_info=True)
            return error_response("关键词绑定文件暂时不可用", status_code=500)

    async def keywords_files_delete(self):
        if denied := self._keywords_guard():
            return denied
        try:
            payload = await self._json_body()
            if payload is None or not isinstance(payload.get("path"), str):
                return error_response("请求体必须包含 path", status_code=400)
            return self._ok(await self.keyword_service.delete_file(payload["path"]))
        except StudioServiceError as exc:
            return self._service_error(exc)
        except Exception:
            logger.error("[关键词] 绑定文件删除失败", exc_info=True)
            return error_response("关键词绑定文件暂时不可用", status_code=500)

    async def sessions(self):
        if denied := self._limits_guard():
            return denied
        try:
            return self._ok(
                await self.limits_service.sessions(
                    page=self._query_int("page", 1, minimum=1, maximum=100000),
                    page_size=self._query_int("page_size", 20, minimum=1, maximum=100),
                    search=self._query_text("search", 100).strip(),
                    message_type=self._query_text("message_type", 16) or "all",
                    platform=self._query_text("platform", 1024).strip(),
                )
            )
        except StudioServiceError as exc:
            return self._service_error(exc)
        except Exception:
            logger.error("[限流] 会话查询失败", exc_info=True)
            return error_response("会话列表暂时不可用", status_code=500)

    async def jobs(self):
        if closed := self._closed_response():
            return closed
        return self._ok(_redact_source_urls(self.tracker.active_and_recent()))

    async def jobs_stream(self):
        if closed := self._closed_response():
            return closed
        queue = self.tracker.subscribe()
        snapshot = _redact_source_urls(self.tracker.active_and_recent())

        async def events():
            try:
                logger.debug(f"[WebUI] SSE 快照帧发送: 记录数={len(snapshot)}")
                yield self._sse({"type": "snapshot", "data": snapshot})
                while True:
                    if self._is_closed() or self._web_closed:
                        break
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15)
                    except asyncio.TimeoutError:
                        if self._is_closed() or self._web_closed:
                            break
                        yield ": heartbeat\n\n"
                        continue
                    if self._is_closed() or self._web_closed:
                        break
                    yield self._sse(_redact_source_urls(event))
            finally:
                self.tracker.unsubscribe(queue)

        return stream_response(
            events(),
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @staticmethod
    def _sse(payload: dict[str, Any]) -> str:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return f"data: {body}\n\n"

    async def history(self):
        if closed := self._closed_response():
            return closed
        try:
            page = self._query_int("page", 1, minimum=1, maximum=100)
            size = self._query_int("size", 20, minimum=1, maximum=100)
            keyword = self._query_text("keyword", 100)
            source = self._query_text("source", 32)
            group_id = self._query_text("group_id", 128)
            user_id = self._query_text("user_id", 128)
            plugin_id = self._query_text("plugin_id", 128)
        except StudioServiceError as exc:
            return self._service_error(exc)
        return self._ok(
            _redact_source_urls(
                self.tracker.query_history(
                    page=page,
                    size=size,
                    keyword=keyword,
                    source=source,
                    group_id=group_id,
                    user_id=user_id,
                    **({"plugin_id": plugin_id} if plugin_id else {}),
                )
            )
        )

    @staticmethod
    def _query_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
        raw = request.query.get(name, str(default))
        try:
            value = int(raw)
        except (TypeError, ValueError) as exc:
            raise StudioServiceError(f"{name} 必须是整数") from exc
        if value < minimum or value > maximum:
            raise StudioServiceError(f"{name} 必须在 {minimum} 到 {maximum} 之间")
        return value

    @staticmethod
    def _query_text(name: str, limit: int) -> str:
        value = str(request.query.get(name, "") or "")
        if len(value) > limit:
            raise StudioServiceError(f"{name} 不能超过 {limit} 个字符")
        return value

    async def history_detail(self, job_id: str):
        if closed := self._closed_response():
            return closed
        record = self.tracker.get(str(job_id or ""))
        if record is None:
            return error_response("生成记录不存在", status_code=404)
        references = await asyncio.to_thread(
            self.service.reference_status, record.get("reference_names") or []
        )
        return self._ok(_redact_source_urls({**record, **references}))

    async def rearchive_history(self):
        if closed := self._closed_response():
            return closed
        try:
            payload = await self._json_body()
        except StudioServiceError as exc:
            return self._service_error(exc)
        if payload is None:
            return error_response("请求体必须是有效的 JSON 对象", status_code=400)
        job_id = payload.get("job_id")
        if not isinstance(job_id, str) or not job_id.strip() or len(job_id) > 128:
            return error_response("job_id 必须是 1 到 128 个字符的字符串")
        try:
            result = await self.service.rearchive_history(job_id.strip())
        except StudioServiceError as exc:
            return self._service_error(exc)
        return self._ok(result)

    async def delete_history(self):
        if closed := self._closed_response():
            return closed
        try:
            payload = await self._json_body()
        except StudioServiceError as exc:
            return self._service_error(exc)
        if payload is None:
            return error_response("请求体必须是有效的 JSON 对象", status_code=400)
        job_ids = payload.get("job_ids")
        if not isinstance(job_ids, list) or not job_ids or len(job_ids) > 20:
            return error_response("job_ids 必须是包含 1 到 20 项的数组")
        if any(not isinstance(item, str) or not item.strip() for item in job_ids):
            return error_response("job_ids 只能包含非空字符串")
        result = await self.tracker.delete(job_ids)
        return self._ok(result)

    async def image(self, name: str):
        if closed := self._closed_response():
            return closed
        if not isinstance(name, str) or not _SAFE_FILE_NAME.fullmatch(name):
            return error_response("非法图片文件名", status_code=400)
        try:
            path = self.service.gallery_file(name)
        except StudioServiceError as exc:
            # 画廊未命中时按共享命名空间回退参考图库，其余错误原样返回
            library = getattr(self.service, "reference_library", None)
            if library is None or exc.status_code != 404:
                return self._service_error(exc)
            try:
                path = library.file_path(name)
            except ReferenceLibraryError as fallback_exc:
                return error_response(
                    fallback_exc.message, status_code=fallback_exc.status_code
                )
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        download = str(request.query.get("download", "") or "").lower() in {
            "1",
            "true",
            "yes",
        }
        return file_response(
            path,
            filename=_served_filename(path.name, download),
            content_type=content_type,
            headers={"X-Content-Type-Options": "nosniff"},
        )

    async def image_b64(self, name: str):
        if closed := self._closed_response():
            return closed
        if not isinstance(name, str) or not _SAFE_FILE_NAME.fullmatch(name):
            return error_response("非法图片文件名", status_code=400)
        thumbnail = str(request.query.get("thumb", "") or "").lower() in {
            "1",
            "true",
            "yes",
        }
        try:
            payload = await self.service.gallery_image_base64(
                name,
                thumbnail=thumbnail,
            )
        except StudioServiceError as exc:
            # 画廊未命中时按共享命名空间回退参考图库，其余错误原样返回
            library = getattr(self.service, "reference_library", None)
            if library is None or exc.status_code != 404:
                return self._service_error(exc)
            try:
                payload = await self.service.reference_image_base64(
                    name, thumbnail=thumbnail
                )
            except StudioServiceError as fallback_exc:
                return self._service_error(fallback_exc)
            except ReferenceLibraryError as fallback_exc:
                return error_response(
                    fallback_exc.message, status_code=fallback_exc.status_code
                )
        return self._ok(payload)

    async def references_image_b64(self, name: str):
        if closed := self._closed_response():
            return closed
        library = getattr(self.service, "reference_library", None)
        if library is None:
            return error_response("参考图库不可用", status_code=503)
        if not isinstance(name, str) or not _SAFE_FILE_NAME.fullmatch(name):
            return error_response("非法图片文件名", status_code=400)
        thumbnail = str(request.query.get("thumb", "") or "").lower() in {
            "1",
            "true",
            "yes",
        }
        try:
            payload = await self.service.reference_image_base64(
                name, thumbnail=thumbnail
            )
        except StudioServiceError as exc:
            return self._service_error(exc)
        except ReferenceLibraryError as exc:
            return error_response(exc.message, status_code=exc.status_code)
        return self._ok(payload)

    async def preferences(self):
        if closed := self._closed_response():
            return closed
        browser_id = request.cookies.get(_PREFERENCES_COOKIE, "")
        if not _BROWSER_ID.fullmatch(browser_id):
            browser_id = secrets.token_hex(16)
        cookie = (
            f"{_PREFERENCES_COOKIE}={browser_id}; Path={request.path}; "
            "HttpOnly; SameSite=Lax; Max-Age=31536000"
        )
        if request._request.url.scheme == "https":
            cookie += "; Secure"
        # 记忆的选中候选按全部启用候选校验，未入轮询的条目在工作台仍合法。
        candidates = list(
            getattr(self.service.config, "provider_candidates_all", None)
            or getattr(self.service.config, "provider_candidates", [])
            or []
        )
        if request.method == "POST":
            try:
                payload = await self._json_body()
            except StudioServiceError as exc:
                return self._service_error(exc)
            if (
                payload is None
                or type(payload.get("revision")) is not int
                or not 0 <= payload["revision"] <= 2**53 - 1
            ):
                return error_response("无效的浏览器偏好版本", status_code=400)
            preferences = clean_browser_preferences(
                payload.get("preferences"), candidates
            )
            saved = await self.service.preferences.save(
                browser_id, preferences, payload["revision"]
            )
        else:
            saved = await self.service.preferences.load(browser_id)
        value = {
            "revision": saved["revision"],
            "preferences": clean_browser_preferences(
                saved.get("preferences"), candidates
            ),
        }
        return json_response(
            {"status": "ok", "data": value}, headers={"Set-Cookie": cookie}
        )

    async def _provider_call(self, method: str, *, post: bool = False):
        if closed := self._closed_response():
            return closed
        if self.providers_service is None:
            return error_response("供应商配置服务不可用", status_code=503)
        try:
            action = getattr(self.providers_service, method)
            if post:
                payload = await self._json_body()
                if payload is None:
                    return error_response(
                        "请求体必须是有效的 JSON 对象", status_code=400
                    )
                result = await action(payload)
            else:
                result = await action()
            return json_response(
                {"status": "ok", "data": result}, headers={"Cache-Control": "no-store"}
            )
        except StudioServiceError as exc:
            return self._service_error(exc)
        except Exception as exc:
            logger.error("[WebUI] 供应商管理请求失败: %s", type(exc).__name__)
            return error_response("供应商管理请求失败", status_code=500)

    async def providers(self):
        if closed := self._closed_response():
            return closed
        post = request.method == "POST"
        return await self._provider_call(
            "save_config" if post else "get_config", post=post
        )

    async def vision_providers(self):
        return await self._provider_call("get_vision_providers")

    async def provider_models(self):
        return await self._provider_call("fetch_models", post=True)

    async def capabilities(self):
        if closed := self._closed_response():
            return closed
        return self._ok(self.service.capabilities())

    async def generate(self):
        if closed := self._closed_response():
            return closed
        try:
            payload = await self._json_body()
            if payload is None:
                return error_response("请求体必须是有效的 JSON 对象", status_code=400)
            requester = {
                "user_id": "",
                "user_name": str(getattr(request, "username", "") or "")[:200],
                "group_id": "",
            }
            result = await self.service.generate(payload, requester=requester)
        except StudioServiceError as exc:
            return self._service_error(exc)
        except Exception as exc:
            logger.error(f"[WebUI] 发起生成失败: {exc}", exc_info=True)
            return error_response("发起生成失败", status_code=500)
        return self._ok(result, status_code=202)

    async def upload(self):
        if closed := self._closed_response():
            return closed
        async with self._upload_request_lock:
            if closed := self._closed_response():
                return closed
            return await self._upload()

    async def _upload(self):
        try:
            config = getattr(self.service, "config", None)
            maximum = (
                min(max(int(getattr(config, "webui_upload_max_mb", 20)), 1) * 4, 200)
                * 1024
                * 1024
                + 65536
            )
            with _bounded_request(maximum):
                uploaded = await request.files()
            files = []
            for key in uploaded.keys():
                files.extend(uploaded.getlist(key))
            names = await self.service.save_uploads(files)
        except StudioServiceError as exc:
            return self._service_error(exc)
        except Exception as exc:
            logger.error(f"[WebUI] 上传参考图失败: {exc}", exc_info=True)
            return error_response("上传参考图失败", status_code=400)
        return self._ok({"names": names})

    def _references_guard(self):
        if closed := self._closed_response():
            return closed
        if getattr(self.service, "reference_library", None) is None:
            return error_response("参考图库不可用", status_code=503)
        return None

    async def references(self):
        if denied := self._references_guard():
            return denied
        library = self.service.reference_library
        try:
            if request.method == "POST":
                payload = await self._json_body()
                if payload is None:
                    return error_response(
                        "请求体必须是有效的 JSON 对象", status_code=400
                    )
                if payload.get("id"):
                    result = await self.service.update_reference_from_payload(payload)
                    return self._ok(result)
                result = await self.service.save_reference_from_payload(payload)
                return self._ok(result, status_code=201)
            return self._ok({"references": library.list_references()})
        except ReferenceLibraryError as exc:
            return error_response(exc.message, status_code=exc.status_code)
        except StudioServiceError as exc:
            return self._service_error(exc)
        except Exception as exc:
            logger.error(f"[WebUI] 参考图库操作失败: {exc}", exc_info=True)
            return error_response("参考图库操作失败", status_code=500)

    async def references_delete(self):
        if denied := self._references_guard():
            return denied
        payload = await self._json_body()
        if payload is None:
            return error_response("请求体必须是有效的 JSON 对象", status_code=400)
        try:
            await self.service.delete_reference_entry(str(payload.get("id") or ""))
        except ReferenceLibraryError as exc:
            return error_response(exc.message, status_code=exc.status_code)
        except StudioServiceError as exc:
            return self._service_error(exc)
        except Exception as exc:
            logger.error(f"[WebUI] 删除参考图失败: {exc}", exc_info=True)
            return error_response("删除参考图失败", status_code=500)
        return self._ok({"deleted": True})

    async def references_image(self, name: str):
        if closed := self._closed_response():
            return closed
        library = getattr(self.service, "reference_library", None)
        if library is None:
            return error_response("参考图库不可用", status_code=503)
        try:
            path = library.file_path(name)
        except ReferenceLibraryError as exc:
            return error_response(exc.message, status_code=exc.status_code)
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        download = str(request.query.get("download", "") or "").lower() in {
            "1",
            "true",
            "yes",
        }
        return file_response(
            path,
            filename=_served_filename(path.name, download),
            content_type=content_type,
            headers={"X-Content-Type-Options": "nosniff"},
        )

    @staticmethod
    async def _json_body() -> dict[str, Any] | None:
        sentinel = object()
        with _bounded_request(_JSON_MAX_BYTES):
            payload = await request.json(default=sentinel)
        if payload is sentinel or not isinstance(payload, dict):
            return None
        if not _valid_json_value(payload):
            return None
        return payload

    def _templates_guard(self):
        if closed := self._closed_response():
            return closed
        if self.templates_service is None:
            return error_response("提示词模板服务不可用", status_code=503)
        return None

    async def templates(self):
        if denied := self._templates_guard():
            return denied
        try:
            if request.method == "POST":
                payload = await self._json_body()
                if payload is None:
                    return error_response(
                        "请求体必须是有效的 JSON 对象", status_code=400
                    )
                result = await self._templates_write(payload)
            else:
                result = {"templates": self.templates_service.list_templates()}
            return json_response(
                {"status": "ok", "data": result}, headers={"Cache-Control": "no-store"}
            )
        except StudioServiceError as exc:
            return self._service_error(exc)
        except TemplateValidationError as exc:
            return error_response(str(exc), status_code=400)
        except Exception:
            logger.error("[模板广场] 模板请求失败", exc_info=True)
            return error_response("提示词模板暂时不可用", status_code=500)

    async def _templates_write(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = str(payload.get("action") or "").strip()
        if action == "delete":
            template_id = payload.get("id")
            target = self.templates_service.get(template_id)
            await self.templates_service.save(payload)
            await self.templates_service.drop_asset((target or {}).get("preview"))
            return {"id": template_id}
        return await self.templates_service.save(payload)

    async def templates_export(self):
        if denied := self._templates_guard():
            return denied
        try:
            package = self.templates_service.export_package()
        except Exception:
            logger.error("[模板广场] 导出模板包失败", exc_info=True)
            return error_response("导出模板包失败", status_code=500)
        return json_response({"status": "ok", "data": package})

    async def templates_import(self):
        if denied := self._templates_guard():
            return denied
        try:
            payload = await self._json_body()
            if payload is None:
                return error_response("请求体必须是有效的 JSON 对象", status_code=400)
            result = await self.templates_service.import_package(payload)
            return self._ok(result)
        except StudioServiceError as exc:
            return self._service_error(exc)
        except TemplateValidationError as exc:
            return error_response(str(exc), status_code=400)
        except Exception:
            logger.error("[模板广场] 导入模板包失败", exc_info=True)
            return error_response("导入模板包失败", status_code=500)

    async def template_asset(self):
        if denied := self._templates_guard():
            return denied
        try:
            payload = await self._json_body()
            if payload is None:
                return error_response("请求体必须是有效的 JSON 对象", status_code=400)
            name = await self.templates_service.save_asset_from_gallery(
                str(payload.get("image_name") or "")
            )
        except StudioServiceError as exc:
            return self._service_error(exc)
        except Exception:
            logger.error("[模板广场] 保存模板预览图失败", exc_info=True)
            return error_response("保存模板预览图失败", status_code=500)
        return self._ok({"name": name})

    async def template_asset_file(self, name: str):
        if closed := self._closed_response():
            return closed
        if self.templates_service is None:
            return error_response("提示词模板服务不可用", status_code=503)
        try:
            path = self.templates_service.asset_file(name)
        except StudioServiceError as exc:
            return self._service_error(exc)
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return file_response(
            path,
            filename=_served_filename(path.name, False),
            content_type=content_type,
            headers={"X-Content-Type-Options": "nosniff"},
        )

    async def templates_hub(self):
        if denied := self._templates_guard():
            return denied
        try:
            if request.method == "POST":
                payload = await self._json_body()
                if payload is None:
                    return error_response(
                        "请求体必须是有效的 JSON 对象", status_code=400
                    )
                action = str(payload.get("action") or "").strip()
                if action == "upload":
                    result = await self.templates_service.hub_upload(payload.get("id"))
                elif action == "preview":
                    result = self.templates_service.hub_upload_preview(
                        payload.get("id")
                    )
                elif action == "report":
                    result = await self.templates_service.hub_report(
                        payload.get("remote_id") or payload.get("id"),
                        payload.get("reason"),
                    )
                elif action == "update":
                    result = await self.templates_service.hub_update(
                        payload.get("remote_id") or payload.get("id"),
                        payload.get("changes"),
                    )
                elif action == "delete":
                    result = await self.templates_service.hub_delete(
                        payload.get("remote_id") or payload.get("id")
                    )
                else:
                    return error_response("不支持的在线操作", status_code=400)
            elif _is_truthy(self._query_text("state_only", 8)):
                # 只读状态：状态预检不触发上游实时检索。
                result = {
                    "templates": [],
                    "notice": "",
                    "state": self.templates_service.hub_state(),
                }
            else:
                result = await self.templates_service.hub_search(
                    self._query_text("q", 200),
                    tag=self._query_text("tag", 64) or None,
                    limit=self._query_int("limit", 20, minimum=1, maximum=200),
                )
            return json_response(
                {"status": "ok", "data": result}, headers={"Cache-Control": "no-store"}
            )
        except StudioServiceError as exc:
            return self._service_error(exc)
        except Exception:
            logger.error("[模板广场] 在线模板请求失败", exc_info=True)
            return error_response("在线模板暂时不可用", status_code=500)

    async def templates_hub_mine(self):
        if denied := self._templates_guard():
            return denied
        try:
            result = await self.templates_service.hub_mine(
                limit=self._query_int("limit", 50, minimum=1, maximum=50)
            )
        except StudioServiceError as exc:
            return self._service_error(exc)
        except Exception:
            logger.error("[模板广场] 我的在线模板读取失败", exc_info=True)
            return error_response("我的在线模板暂时不可用", status_code=500)
        return self._ok(result)

    async def templates_hub_tags(self):
        if denied := self._templates_guard():
            return denied
        try:
            result = await self.templates_service.hub_tags(
                query=self._query_text("q", 64),
                limit=self._query_int("limit", 20, minimum=1, maximum=50),
            )
        except StudioServiceError as exc:
            return self._service_error(exc)
        except Exception:
            logger.error("[模板广场] 在线标签读取失败", exc_info=True)
            return error_response("在线标签暂时不可用", status_code=500)
        return self._ok(result)

    async def templates_hub_sync(self):
        if denied := self._templates_guard():
            return denied
        try:
            payload = await self._json_body() or {}
            result = await self.templates_service.sync_hub(
                force=payload.get("force") is True
            )
            return self._ok(result)
        except StudioServiceError as exc:
            return self._service_error(exc)
        except Exception:
            logger.error("[模板广场] 在线模板同步失败", exc_info=True)
            return error_response("在线模板同步失败", status_code=500)

    async def templates_hub_import(self):
        if denied := self._templates_guard():
            return denied
        try:
            payload = await self._json_body()
            if payload is None:
                return error_response("请求体必须是有效的 JSON 对象", status_code=400)
            result = await self.templates_service.hub_import(payload.get("ids"))
            return self._ok(result)
        except StudioServiceError as exc:
            return self._service_error(exc)
        except Exception:
            logger.error("[模板广场] 导入在线模板失败", exc_info=True)
            return error_response("导入在线模板失败", status_code=500)

    async def templates_hub_key(self):
        if denied := self._templates_guard():
            return denied
        try:
            if request.method == "GET":
                info = self.templates_service.hub_key_info()
                state = self.templates_service.hub_state()
                result = {
                    **info,
                    "mode": state["mode"],
                }
            elif request.method == "DELETE":
                result = await self.templates_service.hub_key_revoke()
            else:
                payload = await self._json_body()
                if payload is None:
                    return error_response(
                        "请求体必须是有效的 JSON 对象", status_code=400
                    )
                action = str(payload.get("action") or "request").strip()
                if action == "save":
                    result = await self.templates_service.save_hub_key(
                        payload.get("key")
                    )
                elif action == "test":
                    result = await self.templates_service.hub_key_test()
                else:
                    result = await self.templates_service.hub_key_request(
                        str(payload.get("email") or "")
                    )
            return json_response(
                {"status": "ok", "data": result}, headers={"Cache-Control": "no-store"}
            )
        except StudioServiceError as exc:
            return self._service_error(exc)
        except Exception:
            logger.error("[模板广场] 在线密钥操作失败", exc_info=True)
            return error_response("在线密钥操作失败", status_code=500)
