"""WebUI 工作台生成编排、gallery 与上传文件管理。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import math
import mimetypes
import os
import re
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import aiohttp
import cv2
import numpy as np
from astrbot.api import logger
from PIL import Image, ImageOps, UnidentifiedImageError

from .api.reference_pipeline import select_persistent_source_urls
from .core.errors import (
    CoreError,
    QueueFullError,
    QuotaExceededError,
    ReferenceResolveError,
    ServiceClosedError,
    StudioBusyError,
    redact_text,
    redact_url,
)
from .core.path_policy import check_remote_url
from .core.remote_fetch import PROBE_BYTES
from .download_settings import download_candidate, resolve_download_timeouts
from .file_uri import file_uri_to_path
from .generation_tracker import (
    TERMINAL_STATUSES,
    GenerationTracker,
    ReferenceImageUnavailableError,
    _timestamp,
)
from .provider_capabilities import (
    candidate_capability,
    candidate_reference_limit,
    select_candidates,
)
from .provider_runtime import provider_operation
from .provider_settings import candidate_with_overrides
from .studio_parameters import (
    generation_fields,
    native_reference_limit,
    validate_generation_settings,
)
from .studio_preferences import StudioPreferencesStore
from .v2_bridge import build_request as v2_build_request

_SAFE_FILE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
_REMOTE_IMAGE_MAX_BYTES = 20 * 1024 * 1024
_REMOTE_IMAGE_MAX_ATTEMPTS = 3
_REMOTE_IMAGE_RETRY_BACKOFF_SECONDS = (0.25, 0.5)
_REMOTE_IMAGE_RETRY_STATUSES = frozenset({404, 408, 425, 429, 500, 502, 503, 504})
_ARCHIVE_DOWNLOAD_CONCURRENCY = 3
_UPLOAD_QUOTA_BYTES = 200 * 1024 * 1024
_UPLOAD_EXPIRE_HOURS = 24
_CHUNK_SIZE = 1024 * 1024
_THUMBNAIL_MAX_EDGE = 512
_THUMBNAIL_JPEG_QUALITY = 80
_THUMBNAIL_B64_MAX_BYTES = 2 * 1024 * 1024
_ORIGINAL_B64_MAX_BYTES = 8 * 1024 * 1024
_DISPLAY_NAMES = {
    "google": "Google Gemini",
    "gemini_interactions": "Gemini Interactions",
    "openai": "OpenAI Compatible",
    "agnes_ai": "Agnes AI",
    "xai": "xAI",
    "minimax": "MiniMax",
    "openai_images": "OpenAI Images",
    "doubao": "Doubao Seedream",
    "sensenova": "SenseNova",
    "dashscope": "DashScope",
    "modelscope": "ModelScope",
    "siliconflow": "SiliconFlow",
}


class StudioServiceError(Exception):
    """可安全映射为 HTTP 错误响应的工作台异常。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 400,
        data: Any = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.data = data


class _RetryableRemoteImageStatus(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


def _positive_int(value: Any, default: int = 1) -> int:
    try:
        return max(int(value), 1)
    except (TypeError, ValueError):
        return default


def _string(value: Any, *, name: str, limit: int, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise StudioServiceError(f"{name} 必须是字符串")
    value = value.strip()
    if required and not value:
        raise StudioServiceError(f"{name} 不能为空")
    if len(value) > limit:
        raise StudioServiceError(f"{name} 不能超过 {limit} 个字符")
    return value


def _contains_non_finite(value: Any, depth: int = 0) -> bool:
    if depth > 32:
        return True
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, dict):
        return any(_contains_non_finite(item, depth + 1) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_non_finite(item, depth + 1) for item in value)
    return False


class WebStudioService:
    """执行工作台请求，并保证生成结果只引用稳定的 gallery 文件。"""

    def __init__(
        self,
        api_client: Any,
        tracker: GenerationTracker,
        config: Any,
        data_dir: str | Path,
        *,
        rate_limiter: Any = None,
        reference_library: Any = None,
        v2_service_provider: Callable[[], Any] | None = None,
    ) -> None:
        self.api_client = api_client
        self.rate_limiter = rate_limiter
        self.provider_runtime: Any = None
        self._v2_service_provider = v2_service_provider
        self.reference_library = reference_library
        self.tracker = tracker
        self.config = config
        self.data_dir = Path(data_dir)
        self.preferences = StudioPreferencesStore(self.data_dir)
        self.gallery_dir = self.data_dir / "gallery"
        self.upload_dir = self.data_dir / "webui_uploads"
        self._gallery_lock = asyncio.Lock()
        self._upload_lock = asyncio.Lock()
        self._admission_lock = asyncio.Lock()
        self._upload_file_lock = threading.RLock()
        self._upload_ref_counts: dict[str, int] = {}
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def _all_candidates(self) -> list[Any]:
        """全部启用候选（含未入轮询表条目）：工作台可见即可选，与聊天轮询解耦。"""
        return (
            getattr(self.config, "provider_candidates_all", None)
            or getattr(self.config, "provider_candidates", [])
            or []
        )

    def update_api_client(self, api_client: Any) -> None:
        self.api_client = api_client

    @provider_operation("studio")
    async def generate(
        self,
        payload: dict[str, Any],
        requester: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        async with self._admission_lock:
            if self._closed:
                raise StudioServiceError("工作台服务已关闭", status_code=503)
            normalized, warning = self.validate_payload(payload)
            if self.api_client is None:
                raise StudioServiceError("API 客户端尚未初始化", status_code=503)
            v2_service = (
                self._v2_service_provider() if self._v2_service_provider else None
            )
            if v2_service is None:
                raise StudioServiceError("生成服务尚未初始化", status_code=503)
            # 参考图在 _start_v2 的 prepare_references 里入库成短句柄，
            # 提交返回后即可释放上传文件租约。
            leased = self._acquire_uploads(normalized["upload_names"])
            try:
                response = await self._start_v2(v2_service, normalized, requester or {})
            except (CoreError, ReferenceImageUnavailableError) as exc:
                raise self._map_v2_error(exc) from exc
            finally:
                self._release_uploads(leased)
        if warning:
            response["warning"] = warning
        batch_items = normalized.get("batch") or []
        target_count = (
            sum(item["image_count"] for item in batch_items)
            if batch_items
            else normalized["image_count"]
        )
        logger.info(
            f"[WebUI] 工作台任务已受理: job_id={response['job_id']}, "
            f"来源=webui, 供应商={normalized.get('provider')}, "
            f"模型={normalized.get('model')}, 目标张数={target_count}, "
            f"批量条目数={len(batch_items)}, "
            f"参考图数={len(normalized['reference_images'])}"
        )
        return response

    def _v2_common_metadata(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "requested_candidate_id": payload.get("candidate_id"),
            "route_all_candidates": True,
            "seed": payload.get("seed"),
            "generation_settings": payload.get("generation_settings") or {},
            "reference_names": payload["reference_names"],
            "enable_smart_retry": bool(
                getattr(self.config, "enable_smart_retry", True)
            ),
            "max_attempts_per_key": _positive_int(
                getattr(self.config, "max_attempts_per_key", 3), 3
            ),
            "total_timeout": _positive_int(
                getattr(self.config, "total_timeout", 120), 120
            ),
        }

    async def _start_v2(
        self,
        service: Any,
        payload: dict[str, Any],
        requester: dict[str, Any],
    ) -> dict[str, Any]:
        references = await service.prepare_references(
            payload["reference_images"], requester=requester, trusted_local=True
        )
        common = self._v2_common_metadata(payload)
        total_timeout = common["total_timeout"]
        items = payload.get("batch")
        if items is not None:
            children = []
            for item in items:
                children.append(
                    v2_build_request(
                        source="webui",
                        prompt=item["prompt"],
                        resolution=payload.get("resolution"),
                        aspect_ratio=payload.get("aspect_ratio"),
                        provider=payload.get("provider"),
                        model=payload.get("model"),
                        reference_images=references,
                        deadline_seconds=None,
                        requester=requester,
                        negative_prompt=payload.get("negative_prompt"),
                        quality=payload.get("quality"),
                        image_count=item["image_count"],
                        metadata={
                            **common,
                            "item_name": item["name"],
                            "fill_image_count": True,
                            "completion_policy": "studio",
                            "quota": False,
                            "deadline_seconds": total_timeout * item["image_count"],
                        },
                    )
                )
            parent = v2_build_request(
                source="webui",
                prompt="批量生图：" + "、".join(item["name"] for item in items),
                resolution=payload.get("resolution"),
                aspect_ratio=payload.get("aspect_ratio"),
                provider=payload.get("provider"),
                model=payload.get("model"),
                reference_images=(),
                deadline_seconds=None,
                requester=requester,
                image_count=sum(item["image_count"] for item in items),
                metadata={
                    **common,
                    "batch_parent": True,
                    "studio_admission": True,
                    "completion_policy": "studio",
                    "quota": {"cost": len(items), "scope": "global"},
                },
            )
            handle = await service.submit_batch(
                parent,
                children,
                concurrency=_positive_int(
                    getattr(self.config, "batch_concurrency", 3), 3
                ),
            )
            return {"job_id": handle.job_id, "item_job_ids": list(handle.child_job_ids)}

        request = v2_build_request(
            source="webui",
            prompt=payload["prompt"],
            resolution=payload.get("resolution"),
            aspect_ratio=payload.get("aspect_ratio"),
            provider=payload.get("provider"),
            model=payload.get("model"),
            reference_images=references,
            deadline_seconds=total_timeout * payload["image_count"],
            requester=requester,
            negative_prompt=payload.get("negative_prompt"),
            quality=payload.get("quality"),
            image_count=payload["image_count"],
            metadata={
                **common,
                "fill_image_count": True,
                "studio_admission": True,
                "completion_policy": "studio",
                "quota": {"cost": 1, "scope": "global"},
            },
        )
        handle = await service.submit(request)
        return {"job_id": handle.job_id}

    @staticmethod
    def _map_v2_error(error: CoreError | ReferenceImageUnavailableError):
        if isinstance(error, ReferenceImageUnavailableError):
            return StudioServiceError(str(error), status_code=404)
        if isinstance(error, ReferenceResolveError) and error.message.startswith(
            "读取本地参考图失败:"
        ):
            return StudioServiceError(
                "参考图片不存在或正在清理，请重新选择", status_code=404
            )
        if isinstance(error, QuotaExceededError):
            logger.warning(
                "[WebUI] v2 工作台任务被限流拒绝: "
                f"scope={error.details.get('scope')}, "
                f"retry_after={error.details.get('retry_after')}"
            )
            return StudioServiceError(
                error.message or "请求过于频繁，请稍后再试",
                status_code=429,
                data={
                    "scope": error.details.get("scope"),
                    "retry_after": error.details.get("retry_after"),
                },
            )
        if isinstance(error, (StudioBusyError, QueueFullError)):
            logger.warning(
                f"[WebUI] v2 工作台任务被拒绝: code={error.code}, scope=studio"
            )
            return StudioServiceError(error.message, status_code=429)
        if isinstance(error, ServiceClosedError):
            return StudioServiceError(error.message, status_code=503)
        return StudioServiceError(error.message or "生成任务提交失败", status_code=400)

    def validate_payload(
        self,
        payload: Any,
    ) -> tuple[dict[str, Any], str | None]:
        if not isinstance(payload, dict) or _contains_non_finite(payload):
            raise StudioServiceError("请求体必须是有效的 JSON 对象")

        source = dict(payload)
        warning: str | None = None
        if source.get("reuse_job_id") not in (None, ""):
            source, warning = self._apply_reuse(source)

        prompt_present = "prompt" in source and source.get("prompt") is not None
        batch_present = "batch" in source and source.get("batch") is not None
        if prompt_present and batch_present:
            raise StudioServiceError("prompt 与 batch 不能同时提供")
        if not prompt_present and not batch_present:
            raise StudioServiceError("必须提供 prompt 或 batch")

        normalized: dict[str, Any] = {
            "prompt": "",
            "batch": None,
            "resolution": self._optional_text(source.get("resolution"), "resolution"),
            "aspect_ratio": self._optional_text(
                source.get("aspect_ratio"), "aspect_ratio"
            ),
            "quality": self._optional_text(source.get("quality"), "quality"),
            "seed": self._optional_integer(source.get("seed"), "seed"),
            "provider": self._optional_text(source.get("provider"), "provider"),
            "model": self._optional_text(source.get("model"), "model", limit=256),
            "candidate_id": self._optional_text(
                source.get("candidate_id"), "candidate_id"
            ),
            "negative_prompt": self._optional_text(
                source.get("negative_prompt"), "negative_prompt", limit=500
            ),
            "image_count": self._image_count(source.get("image_count", 1)),
            "reference_names": self._name_list(
                source.get("reference_names"), "reference_names"
            ),
            "upload_names": self._name_list(source.get("upload_names"), "upload_names"),
        }
        route_candidates = select_candidates(
            self._all_candidates(),
            provider=normalized["provider"],
            model=normalized["model"],
            candidate_id=normalized["candidate_id"],
        )
        raw_settings = source.get("generation_settings", {})
        if not isinstance(raw_settings, dict):
            raise StudioServiceError("临时生成参数必须是 JSON 对象")
        normalized["generation_settings"] = {}
        if raw_settings:
            if not normalized["candidate_id"] or len(route_candidates) != 1:
                raise StudioServiceError("临时生成参数必须指定有效的供应商候选")
            try:
                normalized["generation_settings"] = validate_generation_settings(
                    route_candidates[0], raw_settings
                )
            except ValueError as exc:
                raise StudioServiceError(str(exc)) from exc
            route_candidates = [
                candidate_with_overrides(
                    route_candidates[0], normalized["generation_settings"]
                )
            ]
        maximum_refs = max(
            (candidate_reference_limit(candidate) for candidate in route_candidates),
            default=0,
        )
        if (
            len(normalized["reference_names"]) + len(normalized["upload_names"])
            > maximum_refs
        ):
            raise StudioServiceError(f"参考图片总数不能超过 {maximum_refs}")
        normalized["reference_images"] = self._resolve_reference_paths(normalized)

        if batch_present:
            normalized["batch"] = self._validate_batch(
                source.get("batch"), normalized["image_count"]
            )
        else:
            normalized["prompt"] = _string(
                source.get("prompt"), name="prompt", limit=2000, required=True
            )

        self._validate_capabilities(normalized, route_candidates)
        return normalized, warning

    def _apply_reuse(
        self,
        payload: dict[str, Any],
    ) -> tuple[dict[str, Any], str | None]:
        if payload.get("batch") is not None:
            raise StudioServiceError("batch 请求不能使用 reuse_job_id")
        reuse_job_id = _string(
            payload.get("reuse_job_id"),
            name="reuse_job_id",
            limit=128,
            required=True,
        )
        record = self.tracker.get(reuse_job_id)
        if record is None or record.get("status") not in TERMINAL_STATUSES:
            raise StudioServiceError("reuse_job_id 不存在或尚未结束")
        defaults: dict[str, Any] = {"prompt": record.get("prompt") or ""}
        defaults.update(record.get("params") or {})
        merged = defaults
        for key, value in payload.items():
            if key != "reuse_job_id":
                merged[key] = value

        warning = None
        reused_route = not any(
            key in payload for key in ("provider", "model", "candidate_id")
        )
        if not reused_route and "candidate_id" not in payload:
            merged["candidate_id"] = None
        if reused_route and (
            merged.get("provider") or merged.get("model") or merged.get("candidate_id")
        ):
            candidates = select_candidates(
                self._all_candidates(),
                provider=merged.get("provider"),
                model=merged.get("model"),
                candidate_id=merged.get("candidate_id"),
            )
            if not candidates:
                merged["provider"] = None
                merged["model"] = None
                merged["candidate_id"] = None
                fallback_candidates = select_candidates(
                    self._all_candidates(),
                    required_parameters={
                        field
                        for field in ("seed", "negative_prompt", "quality")
                        if field in payload and payload[field] not in (None, "")
                    },
                )
                # 继承的高级参数不能阻断默认回退；显式传入的约束仍交给校验。
                for field in ("seed", "negative_prompt"):
                    value = merged.get(field)
                    if field in payload or value is None:
                        continue
                    compatible = select_candidates(
                        fallback_candidates, required_parameters={field}
                    )
                    if field == "seed":
                        compatible = [
                            candidate
                            for candidate in compatible
                            if all(
                                not isinstance(bound, int)
                                or (
                                    isinstance(value, int)
                                    and (
                                        value >= bound
                                        if key == "minimum"
                                        else value <= bound
                                    )
                                )
                                for key, bound in candidate_capability(candidate)
                                .get("parameters", {})
                                .get("seed", {})
                                .items()
                                if key in {"minimum", "maximum"}
                            )
                        ]
                    if compatible:
                        fallback_candidates = compatible
                    else:
                        merged[field] = None
                logger.debug(
                    f"[WebUI] 复用参数供应商回退: job_id={reuse_job_id}, "
                    f"原供应商={record.get('params', {}).get('provider')}, "
                    f"原模型={record.get('params', {}).get('model')}, "
                    f"回退候选数={len(fallback_candidates)}"
                )
                warning = "原记录的供应商或模型已不可用，已回退默认配置"
        if "generation_settings" not in payload and merged.get("generation_settings"):
            candidates = select_candidates(
                self._all_candidates(),
                provider=merged.get("provider"),
                model=merged.get("model"),
                candidate_id=merged.get("candidate_id"),
            )
            inherited = merged["generation_settings"]
            retained = {}
            if candidates and isinstance(inherited, dict):
                for name, value in inherited.items():
                    try:
                        retained.update(
                            validate_generation_settings(candidates[0], {name: value})
                        )
                    except ValueError:
                        continue
                if retained:
                    merged["candidate_id"] = candidates[0].id
            merged["generation_settings"] = retained
            if retained != inherited and not warning:
                warning = "部分历史生成参数已失效，已使用当前供应商默认值"
        if "reference_names" not in payload:
            references = self.reference_status(record.get("reference_names") or [])
            merged["reference_names"] = references["available_reference_names"]
            missing = len(references["missing_reference_names"])
            if missing:
                notice = f"{missing} 张历史参考图已清理，已跳过"
                logger.debug(
                    f"[WebUI] 复用参数参考图缺失: job_id={reuse_job_id}, "
                    f"缺失张数={missing}"
                )
                warning = f"{warning}；{notice}" if warning else notice
        return merged, warning

    def reference_status(self, names: list[str]) -> dict[str, list[str]]:
        available = []
        missing = []
        with self.tracker.gallery_lock:
            for name in dict.fromkeys(self.tracker._clean_images(names)):
                try:
                    self.gallery_file(name)
                except StudioServiceError:
                    # 与 _resolve_reference_paths 相同的共享命名空间回退
                    if self.library_reference_path(name) is None:
                        missing.append(name)
                    else:
                        available.append(name)
                else:
                    available.append(name)
        return {
            "available_reference_names": available,
            "missing_reference_names": missing,
        }

    def library_reference_path(self, name: str) -> Path | None:
        """参考图库按名解析；用于画廊未命中时的共享命名空间回退。"""
        library = self.reference_library
        if library is None:
            return None
        try:
            return library.file_path(name)
        except Exception:
            return None

    async def save_reference_from_payload(
        self, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """把画廊图/上传暂存图存入永久参考图库；标签必填，来源二选一。

        画廊来源走晋升语义：入库后历史句柄改指库文件，画廊原件随即移除。
        """
        library = self.reference_library
        if library is None:
            raise StudioServiceError("参考图库不可用", status_code=503)
        source_file = payload.get("gallery_name") or payload.get("upload_name")
        if not source_file:
            raise StudioServiceError("必须提供 gallery_name 或 upload_name")
        if payload.get("gallery_name") and payload.get("upload_name"):
            raise StudioServiceError("gallery_name 与 upload_name 只能提供一个")
        if payload.get("gallery_name"):
            async with self._gallery_lock:
                gallery_name = str(payload["gallery_name"])
                if gallery_name in self.tracker.protected_reference_names():
                    raise StudioServiceError(
                        "图片正被运行中的任务用作参考图，请稍后再存", status_code=409
                    )
                with self.tracker.gallery_lock:
                    path = self.gallery_file(gallery_name)
                entry = await library.add_file(
                    path,
                    label=payload.get("label"),
                    description=payload.get("description") or "",
                    keywords=payload.get("keywords"),
                    source="gallery",
                    origin=gallery_name,
                )
                await self._finish_reference_promotion(entry, gallery_name)
                return entry
        with self._upload_file_lock:
            root = self.upload_dir.resolve()
            candidate = (self.upload_dir / str(payload["upload_name"])).resolve()
            if candidate.parent != root or not candidate.is_file():
                raise StudioServiceError("参考图片不存在", status_code=404)
            path = candidate
        return await library.add_file(
            path,
            label=payload.get("label"),
            description=payload.get("description") or "",
            keywords=payload.get("keywords"),
            source="upload",
        )

    async def _finish_reference_promotion(
        self, entry: dict[str, Any], origin: str
    ) -> None:
        """晋升收尾：历史句柄改指库文件，清除事务标记，再移除画廊原件。"""
        library = self.reference_library
        if library is None:  # pragma: no cover - 调用方已检查
            return
        await self.tracker.rename_image_name(origin, entry["file"])
        try:
            await library.clear_origin(entry["id"])
        except Exception as exc:
            logger.warning(
                f"[WebUI] 清除晋升标记失败（将由启动对账补完）: origin={origin}, "
                f"原因={redact_text(str(exc))[:240]}"
            )
        await asyncio.to_thread(self._unlink_gallery_original_sync, origin)

    def _unlink_gallery_original_sync(self, name: str) -> None:
        """移除晋升后的画廊原件及缩略图；失败仅记录，由配额清理兜底。"""
        try:
            with self.tracker.gallery_lock:
                (self.gallery_dir / name).unlink(missing_ok=True)
                (self.gallery_dir / ".thumbs" / f"{name}.jpg").unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(
                f"[WebUI] 删除画廊原件失败: name={name}, "
                f"原因={redact_text(str(exc))[:240]}"
            )

    def reconcile_reference_promotions(self) -> None:
        """启动期补完中断的晋升事务；仅初始化期调用。"""
        library = self.reference_library
        if library is None or not self.tracker.enabled:
            return
        for entry in library.list_references():
            origin = entry.get("origin")
            if not origin:
                continue
            try:
                self.tracker.rename_image_name_sync(origin, entry["file"])
                library.clear_origin_sync(entry["id"])
                self._unlink_gallery_original_sync(origin)
            except Exception as exc:
                logger.warning(
                    f"[WebUI] 晋升对账失败: origin={origin}, "
                    f"原因={redact_text(str(exc))[:240]}"
                )

    async def update_reference_from_payload(
        self, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """按 id 更新参考图元数据；label/description/keywords 仅更新出现的字段。"""
        library = self.reference_library
        if library is None:
            raise StudioServiceError("参考图库不可用", status_code=503)
        entry_id = str(payload.get("id") or "")
        if not entry_id:
            raise StudioServiceError("必须提供参考图 id")
        return await library.update(
            entry_id,
            label=payload.get("label"),
            description=payload.get("description"),
            keywords=payload.get("keywords"),
        )

    async def delete_reference_entry(self, entry_id: str) -> None:
        """删除参考图条目；文件仍被历史引用时降级回画廊，无引用才删除。"""
        library = self.reference_library
        if library is None:
            raise StudioServiceError("参考图库不可用", status_code=503)
        entry = library.get(entry_id)
        if entry is None:
            raise StudioServiceError("参考图不存在", status_code=404)
        if entry["file"] in self.tracker.protected_reference_names():
            raise StudioServiceError(
                "图片正被运行中的任务用作参考图，请稍后再删", status_code=409
            )
        result = await library.remove(entry_id)
        if result["shared"]:
            return
        file_name = result["file"]
        if await self.tracker.image_used_by_records(file_name):
            await asyncio.to_thread(self._demote_reference_file_sync, file_name)
            logger.info(f"[WebUI] 参考图文件仍有历史引用，降级回画廊: file={file_name}")
            return
        await asyncio.to_thread(self._delete_reference_file_sync, file_name)

    def _demote_reference_file_sync(self, file_name: str) -> None:
        """库文件降级回画廊：同名搬移保住历史句柄，交还配额清理管理。"""
        library = self.reference_library
        if library is None:
            return
        source = library.directory / file_name
        if not source.is_file():
            return
        with self.tracker.gallery_lock:
            self.gallery_dir.mkdir(parents=True, exist_ok=True)
            os.replace(source, self.gallery_dir / file_name)

    def _delete_reference_file_sync(self, file_name: str) -> None:
        """无引用时删除库文件。"""
        library = self.reference_library
        if library is None:
            return
        (library.directory / file_name).unlink(missing_ok=True)

    async def reference_image_base64(
        self, name: str, *, thumbnail: bool = False
    ) -> dict[str, Any]:
        """参考图库图片的 base64 读取；缩略图复用画廊管线与缓存。"""
        library = self.reference_library
        if library is None:
            raise StudioServiceError("参考图库不可用", status_code=503)
        path = library.file_path(name)
        return await asyncio.to_thread(
            self._reference_image_base64_sync, path, thumbnail
        )

    def _reference_image_base64_sync(
        self, path: Path, thumbnail: bool
    ) -> dict[str, Any]:
        preview = False
        if thumbnail:
            raw = self._thumbnail_bytes(path)
            mime_type = (
                "image/svg+xml" if path.suffix.lower() == ".svg" else "image/jpeg"
            )
            limit = _THUMBNAIL_B64_MAX_BYTES
            error_message = "缩略图响应超过 2MB 限制"
        else:
            limit = _ORIGINAL_B64_MAX_BYTES
            error_message = "原图响应超过 8MB 限制，请使用下载功能"
            try:
                with path.open("rb") as stream:
                    raw = stream.read(limit // 4 * 3 + 1)
            except OSError as exc:
                raise StudioServiceError("图片读取失败", status_code=500) from exc
            mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            if ((len(raw) + 2) // 3) * 4 > limit:
                raw = self._preview_bytes(path)
                mime_type = (
                    "image/svg+xml" if path.suffix.lower() == ".svg" else "image/jpeg"
                )
                preview = True
        if ((len(raw) + 2) // 3) * 4 > limit:
            raise StudioServiceError(error_message, status_code=413)
        encoded = base64.b64encode(raw).decode("ascii")
        if len(encoded) > limit:
            raise StudioServiceError(error_message, status_code=413)
        return {"mime": mime_type, "b64": encoded, "preview": preview}

    @staticmethod
    def _optional_text(value: Any, name: str, *, limit: int = 128) -> str | None:
        if value in (None, ""):
            return None
        return _string(value, name=name, limit=limit, required=True)

    @staticmethod
    def _image_count(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise StudioServiceError("image_count 必须是 1 到 10 的整数")
        try:
            count = int(value)
        except (TypeError, ValueError) as exc:
            raise StudioServiceError("image_count 必须是 1 到 10 的整数") from exc
        if count < 1 or count > 10 or str(value).strip() != str(count):
            raise StudioServiceError("image_count 必须是 1 到 10 的整数")
        return count

    @staticmethod
    def _optional_integer(value: Any, name: str) -> int | None:
        if value in (None, ""):
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise StudioServiceError(f"{name} 必须是整数")
        return value

    @staticmethod
    def _name_list(value: Any, name: str) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise StudioServiceError(f"{name} 必须是数组")
        names = []
        for item in value:
            if not isinstance(item, str) or not _SAFE_FILE_NAME.fullmatch(item):
                raise StudioServiceError(f"{name} 包含非法文件名")
            if Path(item).name != item:
                raise StudioServiceError(f"{name} 包含非法文件名")
            names.append(item)
        return names

    def _resolve_reference_paths(self, payload: dict[str, Any]) -> list[str]:
        sources = [
            (self.gallery_dir, "reference_names", "画廊"),
            (self.upload_dir, "upload_names", "上传暂存"),
        ]
        # 参考图库文件与画廊共用 reference_names 命名空间：
        # 画廊找不到时回退查 references/，两处都无才报错。
        paths = []
        for directory, key, source_name in sources:
            logger.debug(
                f"[WebUI] 参考图解析: 来源={source_name}, 数量={len(payload[key])}"
            )
            root = directory.resolve()
            for name in payload[key]:
                path = (directory / name).resolve()
                if path.parent != root or not path.is_file():
                    fallback = (
                        self.library_reference_path(name)
                        if key == "reference_names"
                        else None
                    )
                    if fallback is None:
                        raise StudioServiceError(f"参考图片不存在: {name}")
                    path = fallback
                paths.append(str(path))
        return paths

    def _validate_batch(self, value: Any, default_count: int) -> list[dict[str, Any]]:
        if not isinstance(value, list) or not value:
            raise StudioServiceError("batch 必须是非空数组")
        maximum = max(int(getattr(self.config, "batch_max_tasks", 20)), 1)
        if len(value) > maximum:
            raise StudioServiceError(f"batch 任务数不能超过 {maximum}")
        items = []
        for index, item in enumerate(value, start=1):
            if not isinstance(item, dict):
                raise StudioServiceError(f"batch 第 {index} 项必须是对象")
            items.append(
                {
                    "name": _string(
                        item.get("name"),
                        name=f"batch 第 {index} 项 name",
                        limit=64,
                        required=True,
                    ),
                    "prompt": _string(
                        item.get("prompt"),
                        name=f"batch 第 {index} 项 prompt",
                        limit=2000,
                        required=True,
                    ),
                    "image_count": self._image_count(
                        item.get("image_count", default_count)
                    ),
                }
            )
        budget = max(
            int(getattr(self.config, "webui_batch_total_budget", 40)),
            1,
        )
        if sum(item["image_count"] for item in items) > budget:
            raise StudioServiceError(f"批量图片总预算不能超过 {budget}")
        return items

    def _validate_capabilities(
        self, payload: dict[str, Any], configured: list[Any]
    ) -> None:
        if not self._all_candidates():
            raise StudioServiceError("没有可用的供应商配置", status_code=503)
        required = set()
        if payload.get("negative_prompt"):
            required.add("negative_prompt")
        if payload.get("quality"):
            required.add("quality")
        if payload.get("seed") is not None:
            required.add("seed")
        candidates = select_candidates(
            configured,
            provider=payload.get("provider"),
            model=payload.get("model"),
            candidate_id=payload.get("candidate_id"),
            has_reference_images=bool(payload.get("reference_images")),
            required_parameters=required,
        )
        if not candidates:
            raise StudioServiceError("没有匹配本次请求能力的供应商或模型")
        reference_count = len(payload.get("reference_images") or [])
        candidates = [
            candidate
            for candidate in candidates
            if candidate_reference_limit(candidate) >= reference_count
        ]
        if not candidates:
            raise StudioServiceError("参考图片数量超过目标候选上限")

        for field in ("resolution", "aspect_ratio", "quality"):
            value = payload.get(field)
            if value is None:
                continue
            accepted = []
            legal: set[str] = set()
            for candidate in candidates:
                descriptor = (
                    candidate_capability(candidate).get("parameters", {}).get(field, {})
                )
                allowed = descriptor.get("enum")
                if allowed:
                    legal.update(str(item) for item in allowed)
                    if value in allowed:
                        accepted.append(candidate)
                elif descriptor:
                    accepted.append(candidate)
            if not accepted:
                raise StudioServiceError(
                    f"{field} 不受目标供应商支持",
                    data={"field": field, "allowed": sorted(legal)},
                )
            candidates = accepted

        seed = payload.get("seed")
        if seed is None:
            payload["candidate_id"] = str(candidates[0].id)
            return
        accepted = []
        minimums: list[int] = []
        maximums: list[int] = []
        for candidate in candidates:
            descriptor = (
                candidate_capability(candidate).get("parameters", {}).get("seed", {})
            )
            if descriptor.get("type") != "integer":
                continue
            minimum = descriptor.get("minimum")
            maximum = descriptor.get("maximum")
            if isinstance(minimum, int):
                minimums.append(minimum)
                if seed < minimum:
                    continue
            if isinstance(maximum, int):
                maximums.append(maximum)
                if seed > maximum:
                    continue
            accepted.append(candidate)
        if not accepted:
            data: dict[str, Any] = {"field": "seed"}
            if minimums:
                data["minimum"] = min(minimums)
            if maximums:
                data["maximum"] = max(maximums)
            raise StudioServiceError("seed 不受目标供应商支持", data=data)
        payload["candidate_id"] = str(accepted[0].id)

    async def archive_images(
        self,
        image_urls: list[str] | None,
        image_paths: list[str] | None,
        *,
        candidate_id: str | None = None,
        candidate_ids: dict[str, str | None] | None = None,
        job_id: str | None = None,
    ) -> list[str]:
        sources = [
            str(item) for item in (image_urls or []) + (image_paths or []) if item
        ]
        return await self.archive_sources(
            sources,
            candidate_ids=dict.fromkeys(sources, candidate_id) | (candidate_ids or {}),
            job_id=job_id,
        )

    # 启动时纳入管理的历史生成图前缀（其余前缀仍按缓存处理）
    _LEGACY_IMAGE_PREFIXES = ("gemini_image_", "gemini_advanced_image_")

    def import_legacy_images(self) -> int:
        """把 images/ 发送目录中的存量生成图迁入 gallery 并补录历史记录。

        同步方法，仅在插件初始化期调用；已归档内容按 尺寸+SHA256 去重，
        无法解码的文件按旧清理语义直接删除。

        历史记录关闭（tracker 未启用）时整体跳过：旧图保留在 images/ 原位。
        否则图片会被移走却不建档，成为画廊容量整理可删除的孤儿文件。
        """
        if not getattr(self.tracker, "enabled", True):
            return 0
        images_dir = self.data_dir / "images"
        if not images_dir.is_dir():
            return 0
        try:
            candidates = sorted(
                (
                    path
                    for path in images_dir.iterdir()
                    if path.is_file()
                    and path.name.startswith(self._LEGACY_IMAGE_PREFIXES)
                ),
                key=lambda path: path.stat().st_mtime,
            )
        except OSError:
            return 0
        if not candidates:
            return 0

        # gallery 现有文件按尺寸分组，尺寸命中再比哈希
        hashes_by_size: dict[int, set[str]] = {}
        if self.gallery_dir.is_dir():
            for existing in self.gallery_dir.iterdir():
                try:
                    if not existing.is_file():
                        continue
                    size = existing.stat().st_size
                except OSError:
                    continue
                hashes_by_size.setdefault(size, set()).add(
                    hashlib.sha256(existing.read_bytes()).hexdigest()
                )

        self.gallery_dir.mkdir(parents=True, exist_ok=True)
        records: list[dict[str, Any]] = []
        for path in candidates:
            try:
                data = path.read_bytes()
                file_mtime = path.stat().st_mtime
            except OSError:
                continue
            try:
                extension = self._validate_image_bytes(data, allow_svg=True)
            except StudioServiceError:
                path.unlink(missing_ok=True)
                continue
            digest = hashlib.sha256(data).hexdigest()
            if digest in hashes_by_size.get(len(data), set()):
                # 上一会话已归档过同内容图片，仅移除发送目录冗余副本
                path.unlink(missing_ok=True)
                continue
            name = self._gallery_name(extension)
            try:
                os.replace(path, self.gallery_dir / name)
            except OSError as exc:
                logger.warning(f"[WebUI] 历史图片迁移失败 {path.name}: {exc}")
                continue
            hashes_by_size.setdefault(len(data), set()).add(digest)
            created_at = _timestamp(datetime.fromtimestamp(file_mtime, tz=UTC))
            records.append(
                {
                    "job_id": f"legacy-{uuid.uuid4().hex[:12]}",
                    "parent_job_id": None,
                    "item_name": None,
                    "source": "legacy",
                    "status": "succeeded",
                    "prompt": "",
                    "params": {},
                    "requester": {"user_id": "", "user_name": "", "group_id": ""},
                    "created_at": created_at,
                    "finished_at": created_at,
                    "duration_ms": 0,
                    "requested_images": 1,
                    "generated_images": 1,
                    "images": [name],
                    "text_content": "",
                    "error": None,
                    "stats": {},
                }
            )
        imported = self.tracker.import_legacy(records)
        if imported:
            logger.info(f"[WebUI] 已把 {imported} 张历史生成图纳入画廊管理")
        return imported

    async def archive_sources(
        self,
        sources: list[str],
        *,
        candidate_ids: dict[str, str | None] | None = None,
        job_id: str | None = None,
    ) -> list[str]:
        candidate_ids = candidate_ids or {}
        # 下载失败也要记住出图候选，重试时不能借用另一轮的代理或超时。
        source_images = {
            url: {"url": url, "image": None, "candidate_id": candidate_ids.get(url)}
            for url in select_persistent_source_urls(sources)
        }
        ordered_sources: list[str] = []
        seen: set[str] = set()
        for source in sources:
            if source in seen:
                continue
            seen.add(source)
            ordered_sources.append(source)

        semaphore = asyncio.Semaphore(_ARCHIVE_DOWNLOAD_CONCURRENCY)

        async def prepare_source(
            source: str,
        ) -> tuple[str, str | None, bytes, str] | None:
            candidate_id = candidate_ids.get(source)
            try:
                async with semaphore:
                    if source.startswith(("http://", "https://")):
                        data = await self._download_remote_image(
                            source, candidate_id=candidate_id
                        )
                    else:
                        path = file_uri_to_path(source) or Path(source)
                        data = await asyncio.to_thread(path.read_bytes)
                    extension = await asyncio.to_thread(
                        self._validate_image_bytes, data, allow_svg=True
                    )
                return source, candidate_id, data, extension
            except Exception as exc:
                logger.warning(
                    f"[WebUI] gallery 归档失败: {type(exc).__name__}: {exc or '无详细信息'}"
                )
                return None

        ready_items = [
            item
            for item in await asyncio.gather(
                *(prepare_source(source) for source in ordered_sources)
            )
            if item is not None
        ]
        async with self._gallery_lock:
            return await self._archive_sources(
                ready_items,
                source_images,
                candidate_ids,
                job_id,
            )

    async def _archive_sources(
        self,
        ready_items: list[tuple[str, str | None, bytes, str]],
        source_images: dict[str, dict[str, Any]],
        candidate_ids: dict[str, str | None],
        job_id: str | None,
    ) -> list[str]:
        self.gallery_dir.mkdir(parents=True, exist_ok=True)
        written: list[str] = []
        written_pairs: list[tuple[str, str, str | None]] = []
        keep_files = False
        try:
            for source, candidate_id, data, extension in ready_items:
                name = self._gallery_name(extension)
                written.append(name)
                try:
                    write = asyncio.create_task(
                        asyncio.to_thread(
                            self._write_atomic, self.gallery_dir / name, data
                        )
                    )
                    try:
                        await asyncio.shield(write)
                    except asyncio.CancelledError:
                        # 取消后仍等写盘线程完成 os.replace 再进入外层清理，避免二次取消留下孤儿文件。
                        while not write.done():
                            try:
                                await asyncio.shield(write)
                            except asyncio.CancelledError:
                                continue
                        write.result()
                        raise
                except Exception as exc:
                    written.remove(name)
                    (self.gallery_dir / name).unlink(missing_ok=True)
                    logger.warning(
                        f"[WebUI] gallery 归档失败: {type(exc).__name__}: "
                        f"{exc or '无详细信息'}"
                    )
                    continue
                written_pairs.append((source, name, candidate_id))

            has_space = await self._enforce_gallery_quota_locked(set(written))
            if not has_space:
                await asyncio.to_thread(
                    self.tracker._delete_gallery_files, set(written)
                )
                written.clear()
                raise StudioServiceError("画廊空间不足以保存本次结果", status_code=507)

            def canonical_url(url: str) -> str | None:
                cleaned = GenerationTracker.clean_source_urls([url])
                return cleaned[0] if cleaned else None

            clean_candidates: dict[str, str | None] = {}
            for raw in source_images:
                key = canonical_url(raw)
                if key is not None:
                    clean_candidates[key] = candidate_ids.get(raw)

            clean_successes: dict[str, tuple[str, str | None]] = {}
            unmapped_successes: list[str] = []
            for source, name, candidate_id in written_pairs:
                key = canonical_url(source)
                if key is None or key in clean_successes:
                    unmapped_successes.append(name)
                else:
                    clean_successes[key] = (name, candidate_id)

            if job_id:
                try:
                    async with self.tracker.edit_archive(job_id) as record:
                        images = record["images"]
                        entries = record["source_images"]
                        source_map = {
                            item.get("url"): item
                            for item in entries
                            if isinstance(item, dict) and item.get("url")
                        }
                        for name in unmapped_successes:
                            if name not in images:
                                images.append(name)

                        def merge_success(
                            key: str, name: str, candidate_id: str | None
                        ) -> None:
                            if name not in images:
                                images.append(name)
                            entry = source_map.get(key)
                            if entry is None:
                                entry = {
                                    "url": key,
                                    "image": name,
                                    "candidate_id": candidate_id,
                                }
                                entries.append(entry)
                                source_map[key] = entry
                            else:
                                entry["image"] = name
                                if candidate_id is not None:
                                    entry["candidate_id"] = candidate_id

                        for key, candidate_id in clean_candidates.items():
                            success = clean_successes.pop(key, None)
                            if success is not None:
                                merge_success(key, *success)
                            elif key not in source_map:
                                entries.append(
                                    {
                                        "url": key,
                                        "image": None,
                                        "candidate_id": candidate_id,
                                    }
                                )
                                source_map[key] = entries[-1]
                        for key, (name, candidate_id) in clean_successes.items():
                            merge_success(key, name, candidate_id)
                except ReferenceImageUnavailableError:
                    # 记录已删除时沿用 update 的静默语义，保留已经落盘的结果供投递使用。
                    pass

            keep_files = True
            archived = [name for _, name, _ in written_pairs]
            logger.info(
                f"[WebUI] gallery 归档完成: 张数={len(archived)}, 文件名列表={archived}"
            )
            return archived
        finally:
            if not keep_files and written:
                referenced = (
                    set((self.tracker.get(job_id) or {}).get("images") or [])
                    if job_id
                    else set()
                )
                for name in set(written) - referenced:
                    (self.gallery_dir / name).unlink(missing_ok=True)

    async def rearchive_history(self, job_id: str) -> dict[str, Any]:
        """重新下载历史公网图，只有确认来源的画廊文件才允许覆盖。"""
        record = self.tracker.get(job_id)
        if record is None:
            raise StudioServiceError("生成记录不存在", status_code=404)
        if record.get("status") not in TERMINAL_STATUSES:
            raise StudioServiceError(
                "任务仍在运行，完成后才能重新归档", status_code=409
            )
        if record.get("batch_parent"):
            raise StudioServiceError(
                "批量父任务不持有图片，请在子任务上重新归档", status_code=409
            )
        if record.get("source") == "keyword":
            raise StudioServiceError("关键词绑定素材由参考图库管理", status_code=409)

        sources = self.tracker.clean_source_urls(record.get("source_urls"))
        if not sources:
            raise StudioServiceError("该记录没有可重新归档的公网图片地址")
        entries = {item["url"]: item for item in record.get("source_images", [])}
        default_id = (record.get("stats") or {}).get("candidate_id") or (
            record.get("params") or {}
        ).get("candidate_id")
        replaced = added = 0
        failed = []
        for index, source in enumerate(dict.fromkeys(sources)):
            entry = entries.get(source, {})
            candidate_id = entry.get("candidate_id") or default_id
            try:
                self._check_archive_target(entry.get("image"))
                data = await self._download_remote_image(
                    source, candidate_id=candidate_id
                )
                extension = await asyncio.to_thread(self._validate_image_bytes, data)
                async with self._gallery_lock:
                    overwritten = await self._store_rearchive(
                        job_id, source, candidate_id, data, extension
                    )
                if overwritten:
                    replaced += 1
                else:
                    added += 1
            except Exception as exc:
                message = f"{type(exc).__name__}: {redact_text(str(exc))}"[:300]
                failed.append({"index": index, "error": message})
                logger.warning(
                    "[WebUI] 重新归档失败: job_id=%s, index=%d, error=%s",
                    job_id,
                    index,
                    message,
                )
        return {
            "job_id": job_id,
            "replaced": replaced,
            "added": added,
            "failed": failed,
        }

    def _check_archive_target(self, name: str | None) -> None:
        if not name:
            return
        library = self.reference_library
        if library and (self.library_reference_path(name) or library.owns_file(name)):
            raise StudioServiceError("图片已存入参考图库，未覆盖原句柄")
        if name in self.tracker.protected_reference_names():
            raise StudioServiceError("图片正在用作参考图，请稍后再试")

    async def _store_rearchive(
        self,
        job_id: str,
        source: str,
        candidate_id: str | None,
        data: bytes,
        extension: str,
    ) -> bool:
        """先暂存并检查画廊容量，再按最新的来源映射替换或补入文件。"""
        self.gallery_dir.mkdir(parents=True, exist_ok=True)
        staged = self.gallery_dir / self._gallery_name(extension)
        try:
            write = asyncio.create_task(
                asyncio.to_thread(self._write_atomic, staged, data)
            )
            try:
                await asyncio.shield(write)
            except asyncio.CancelledError:
                # 等写盘线程退出后再删除暂存文件，避免取消后留下孤儿文件。
                await write
                raise
            async with self.tracker.edit_archive(job_id) as record:
                images = record["images"]
                entries = record["source_images"]
                entry: dict[str, Any] | None = next(
                    (item for item in entries if item["url"] == source), None
                )
                old_name = entry["image"] if entry else None
                if old_name not in images:
                    old_name = None
                self._check_archive_target(old_name)
                path = self.tracker.gallery_image_path(old_name) if old_name else None
                if path and path.name != old_name:
                    raise StudioServiceError("画廊文件指向其他图片，已跳过")
                if (
                    path
                    and path.suffix.lower().replace(".jpeg", ".jpg") != staged.suffix
                ):
                    path = None

                # 覆盖时只计算新旧文件的大小差，容量不足不能淘汰同一记录的旧图。
                if not await self._enforce_gallery_quota_locked(
                    {*images, staged.name}, replacing=path
                ):
                    raise StudioServiceError("画廊空间不足", status_code=507)
                if path:
                    os.replace(staged, path)
                    return True

                if old_name:
                    images[images.index(old_name)] = staged.name
                else:
                    images.append(staged.name)
                if entry is None:
                    entry = {"url": source}
                    entries.append(entry)
                entry.update(image=staged.name, candidate_id=candidate_id)
            return False
        finally:
            # 历史保存失败或任务中途取消时，清理尚未被记录接管的暂存文件。
            if staged.name not in (self.tracker.get(job_id) or {}).get("images", []):
                staged.unlink(missing_ok=True)

    async def _download_remote_image(
        self, url: str, *, candidate_id: str | None = None
    ) -> bytes:
        candidate = download_candidate(self.config, candidate_id)
        settings = getattr(candidate, "settings", None) or {}
        attempt_timeout, total_timeout = resolve_download_timeouts(settings)
        proxy = (
            getattr(candidate, "proxy", None)
            or settings.get("proxy")
            or getattr(self.api_client, "_default_proxy", None)
            or getattr(self.api_client, "proxy", None)
            or getattr(self.config, "proxy", None)
        )
        connector = None
        http_proxy = proxy
        if proxy and proxy.lower().startswith("socks"):
            from aiohttp_socks import ProxyConnector

            connector = ProxyConnector.from_url(proxy)
            http_proxy = None
        elif not proxy:
            connector = aiohttp.TCPConnector()

        loop = asyncio.get_running_loop()
        deadline = loop.time() + total_timeout
        last_url = url
        last_status: int | None = None
        last_error_type = "unknown"
        attempts_made = 0
        try:
            async with asyncio.timeout_at(deadline):
                async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=attempt_timeout),
                    connector=connector,
                ) as session:
                    for attempt in range(1, _REMOTE_IMAGE_MAX_ATTEMPTS + 1):
                        attempts_made = attempt
                        remaining = deadline - loop.time()
                        if remaining <= 0:
                            break
                        attempt_deadline = min(
                            deadline,
                            loop.time() + attempt_timeout,
                        )
                        data = bytearray()
                        current = url
                        try:
                            for hop in range(4):
                                remaining = attempt_deadline - loop.time()
                                if remaining <= 0:
                                    raise asyncio.TimeoutError
                                request_timeout = aiohttp.ClientTimeout(total=remaining)
                                current = check_remote_url(current)
                                last_url = current
                                async with session.get(
                                    current,
                                    proxy=http_proxy,
                                    timeout=request_timeout,
                                    allow_redirects=False,
                                ) as response:
                                    if response.status in {301, 302, 303, 307, 308}:
                                        if hop >= 3:
                                            raise StudioServiceError(
                                                "远程图片重定向超过 3 次"
                                            )
                                        location = response.headers.get("Location", "")
                                        if not location:
                                            raise StudioServiceError(
                                                "远程图片重定向缺少目标地址"
                                            )
                                        current = urljoin(current, location)
                                        continue
                                    if response.status in _REMOTE_IMAGE_RETRY_STATUSES:
                                        raise _RetryableRemoteImageStatus(
                                            response.status
                                        )
                                    if response.status >= 400:
                                        raise StudioServiceError(
                                            f"远程图片下载失败: HTTP {response.status} "
                                            f"{redact_url(current)}"
                                        )
                                    content_length = response.content_length
                                    if (
                                        content_length
                                        and content_length > _REMOTE_IMAGE_MAX_BYTES
                                    ):
                                        raise StudioServiceError("远程图片超过 20MB")
                                    probed = False
                                    async for chunk in response.content.iter_chunked(
                                        _CHUNK_SIZE
                                    ):
                                        data.extend(chunk)
                                        if len(data) > _REMOTE_IMAGE_MAX_BYTES:
                                            raise StudioServiceError(
                                                "远程图片超过 20MB"
                                            )
                                        if not probed and len(data) >= PROBE_BYTES:
                                            # 格式在文件头：先用已收字节判定，不合格就不再读下去。
                                            self._probe_bytes(bytes(data[:PROBE_BYTES]))
                                            probed = True
                                    if not probed and data:
                                        self._probe_bytes(bytes(data[:PROBE_BYTES]))
                                    return bytes(data)
                        except asyncio.CancelledError:
                            raise
                        except _RetryableRemoteImageStatus as exc:
                            last_status = exc.status
                            last_error_type = f"HTTP {exc.status}"
                        except (
                            asyncio.TimeoutError,
                            aiohttp.ClientConnectionError,
                            aiohttp.ClientPayloadError,
                            OSError,
                        ) as exc:
                            last_status = None
                            last_error_type = type(exc).__name__

                        if attempt >= _REMOTE_IMAGE_MAX_ATTEMPTS:
                            break
                        remaining = deadline - loop.time()
                        if remaining <= 0:
                            break
                        delay = _REMOTE_IMAGE_RETRY_BACKOFF_SECONDS[
                            min(
                                attempt - 1,
                                len(_REMOTE_IMAGE_RETRY_BACKOFF_SECONDS) - 1,
                            )
                        ]
                        delay = min(delay, remaining)
                        logger.warning(
                            "[WebUI] gallery 远程图片下载重试: attempt=%d/%d, "
                            "status=%s, url=%s, error=%s",
                            attempt,
                            _REMOTE_IMAGE_MAX_ATTEMPTS,
                            last_status or "-",
                            redact_url(last_url),
                            last_error_type,
                        )
                        await asyncio.sleep(delay)
        except asyncio.TimeoutError:
            raise StudioServiceError(
                f"远程图片下载失败: {redact_url(last_url)} "
                f"（总超时 {total_timeout:g} 秒）"
            ) from None

        if last_status is not None:
            raise StudioServiceError(
                f"远程图片下载失败: HTTP {last_status} {redact_url(last_url)} "
                f"（尝试 {attempts_made}/{_REMOTE_IMAGE_MAX_ATTEMPTS}）"
            )
        raise StudioServiceError(
            f"远程图片下载失败: {redact_url(last_url)} "
            f"（尝试 {attempts_made}/{_REMOTE_IMAGE_MAX_ATTEMPTS}，原因={last_error_type}）"
        )

    # 受支持格式的魔数都在文件头，截断前缀也能判定；像素校验需完整内容。
    _IMAGE_MAGIC_PREFIXES = (
        ("png", (b"\x89PNG\r\n\x1a\n",)),
        ("jpg", (b"\xff\xd8\xff",)),
        ("gif", (b"GIF87a", b"GIF89a")),
        ("bmp", (b"BM",)),
    )

    @classmethod
    def _detect_extension(cls, data: bytes) -> str | None:
        """按魔数识别扩展名，无法识别返回 None。"""

        for extension, prefixes in cls._IMAGE_MAGIC_PREFIXES:
            if data.startswith(prefixes):
                return extension
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "webp"
        return None

    @classmethod
    def _probe_bytes(cls, data: bytes) -> None:
        """用已下载的文件头提前判定格式，不合格就不再读下去。"""

        if cls._detect_extension(data) is None:
            raise StudioServiceError("不支持的图片格式")

    _MAX_SVG_BYTES = 8 * 1024 * 1024

    @classmethod
    def _validate_svg_bytes(cls, data: bytes) -> str:
        """SVG 非位图：校验根元素与体积，不做像素解码。"""

        if len(data) > cls._MAX_SVG_BYTES:
            raise StudioServiceError("SVG 文件超过 8MB 上限")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise StudioServiceError("不支持的图片格式") from exc
        lowered = text.lower()
        if "<svg" not in lowered:
            raise StudioServiceError("不支持的图片格式")
        if "<script" in lowered or "javascript:" in lowered:
            raise StudioServiceError("SVG 内容包含脚本，已拒绝归档")
        return "svg"

    @classmethod
    def _validate_image_bytes(cls, data: bytes, *, allow_svg: bool = False) -> str:
        extension = cls._detect_extension(data)
        if extension is None:
            # 仅画廊归档接受 SVG；上传参考图仍按位图校验，与参考图预处理保持一致
            if not allow_svg:
                raise StudioServiceError("不支持的图片格式")
            return cls._validate_svg_bytes(data)
        try:
            with Image.open(io.BytesIO(data)) as header:
                width, height = header.size
                if width > 8000 or height > 8000:
                    raise StudioServiceError("图片像素尺寸不能超过 8000×8000")
        except StudioServiceError:
            raise
        except (
            UnidentifiedImageError,
            OSError,
            ValueError,
            Image.DecompressionBombError,
        ) as exc:
            raise StudioServiceError("图片内容无法解码或像素尺寸超限") from exc
        image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
        if image is None or image.size == 0:
            raise StudioServiceError("图片内容无法解码")
        height, width = image.shape[:2]
        if width > 8000 or height > 8000:
            raise StudioServiceError("图片像素尺寸不能超过 8000×8000")
        return extension

    @staticmethod
    def _gallery_name(extension: str) -> str:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        return f"gemini_studio_{stamp}_{uuid.uuid4().hex[:12]}.{extension}"

    @staticmethod
    def _write_atomic(path: Path, data: bytes) -> None:
        temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            temp.write_bytes(data)
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)

    async def enforce_gallery_quota(self) -> None:
        async with self._gallery_lock:
            await self._enforce_gallery_quota_locked(set())

    async def _enforce_gallery_quota_locked(
        self, protected: set[str], *, replacing: Path | None = None
    ) -> bool:
        try:
            maximum_mb = float(getattr(self.config, "webui_gallery_max_size_mb", 512))
        except (TypeError, ValueError):
            maximum_mb = 512
        if maximum_mb <= 0 or not self.gallery_dir.is_dir():
            return True
        maximum = int(maximum_mb * 1024 * 1024)
        if replacing is not None:
            maximum += replacing.stat().st_size
        records = self.tracker.records_snapshot()
        return await asyncio.to_thread(
            self._enforce_gallery_quota_sync, maximum, records, protected
        )

    def _enforce_gallery_quota_sync(
        self,
        maximum: int,
        records: list[dict[str, Any]],
        protected: set[str] | None = None,
    ) -> bool:
        with self.tracker.gallery_lock:
            return self._enforce_gallery_quota_files(
                maximum, records, set(protected or ())
            )

    def _enforce_gallery_quota_files(
        self, maximum: int, records: list[dict[str, Any]], protected: set[str]
    ) -> bool:
        # 在线程持有 gallery_lock 时读取最新租用关系，避免旧快照漏掉新任务。
        protected.update(self.tracker.protected_reference_names())
        files = {
            path.name: path
            for path in self.gallery_dir.iterdir()
            if path.is_file() and not path.is_symlink()
        }
        cache_dir = self.gallery_dir / ".thumbs"
        thumbnails = {}
        if cache_dir.is_dir() and not cache_dir.is_symlink():
            thumbnails = {
                path.name: path for path in cache_dir.iterdir() if path.is_file()
            }
        sizes: dict[Path, int] = {}
        mtimes: dict[Path, float] = {}
        for path in [*files.values(), *thumbnails.values()]:
            try:
                stat = path.lstat()
                sizes[path] = stat.st_size
                mtimes[path] = stat.st_mtime
            except OSError:
                continue
        total = sum(sizes.values())
        original_total = total

        def remove(path: Path) -> None:
            nonlocal total
            try:
                path.unlink(missing_ok=True)
            except OSError:
                return
            total -= sizes.pop(path, 0)

        # 缓存可重建，先清孤儿和超额缩略图，避免只浏览画廊就挤掉原图。
        for name, path in sorted(
            thumbnails.items(), key=lambda item: mtimes.get(item[1], 0)
        ):
            if name.removesuffix(".jpg") not in files or total > maximum:
                remove(path)

        groups: dict[str, list[dict[str, Any]]] = {}
        for record in records:
            group_id = str(record.get("parent_job_id") or record.get("job_id") or "")
            groups.setdefault(group_id, []).append(record)
        ordered = sorted(
            groups.values(),
            key=lambda group: str(group[0].get("created_at") or ""),
        )
        removed: set[str] = set()
        removed_groups = 0
        for group in ordered:
            names = {
                str(name) for record in group for name in record.get("images") or []
            }
            if any(record.get("status") in {"queued", "running"} for record in group):
                protected.update(names)
        for group in ordered:
            if total <= maximum:
                break
            names = {
                str(name) for record in group for name in record.get("images") or []
            }
            if names & protected:
                continue
            removed_before_group = len(removed)
            for record in group:
                for name in record.get("images") or []:
                    path = files.get(str(name))
                    if path is None:
                        continue
                    remove(path)
                    thumbnail = thumbnails.get(f"{name}.jpg")
                    if thumbnail is not None:
                        remove(thumbnail)
                    removed.add(str(name))
            if len(removed) > removed_before_group:
                removed_groups += 1

        if total > maximum:
            remaining = sorted(
                (
                    path
                    for name, path in files.items()
                    if name not in removed | protected
                ),
                key=lambda path: mtimes.get(path, 0),
            )
            for path in remaining:
                if total <= maximum:
                    break
                remove(path)
                thumbnail = thumbnails.get(f"{path.name}.jpg")
                if thumbnail is not None:
                    remove(thumbnail)
        released = min(max(original_total - total, 0), original_total)
        if released:
            logger.info(
                f"[WebUI] gallery 容量淘汰完成: 释放量={released} 字节, "
                f"删除组数={removed_groups}"
            )
        return total <= maximum

    async def save_uploads(self, files: list[Any]) -> list[str]:
        try:
            async with self._upload_lock:
                return await self._save_uploads(files)
        finally:
            await self._close_uploads(files)

    async def _save_uploads(self, files: list[Any]) -> list[str]:
        if not files:
            logger.info("[WebUI] 上传被拒绝: 原因=未找到上传文件")
            raise StudioServiceError("未找到上传文件")
        if len(files) > 4:
            logger.info("[WebUI] 上传被拒绝: 原因=单次最多上传 4 个文件")
            raise StudioServiceError("单次最多上传 4 个文件")
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(self._cleanup_uploads_sync)
        saved: list[str] = []
        total_size = 0
        try:
            for upload in files:
                server_stem = f"upload-{uuid.uuid4().hex}"
                try:
                    data = await self._read_upload(upload)
                    extension = await asyncio.to_thread(
                        self._validate_image_bytes, data
                    )
                except StudioServiceError as exc:
                    logger.debug(
                        f"[WebUI] 上传文件校验未通过: 文件名={server_stem}, "
                        f"原因={exc.message}"
                    )
                    raise
                name = f"{server_stem}.{extension}"
                logger.debug(
                    f"[WebUI] 上传文件校验通过: 文件名={name}, "
                    f"大小={len(data)} 字节, 格式={extension}"
                )
                await asyncio.to_thread(
                    self._write_atomic, self.upload_dir / name, data
                )
                saved.append(name)
                total_size += len(data)
            await asyncio.to_thread(self._enforce_upload_quota_sync, set(saved))
            logger.info(
                f"[WebUI] 上传已受理: 文件数={len(saved)}, 总大小={total_size} 字节"
            )
            return saved
        except StudioServiceError as exc:
            for name in saved:
                (self.upload_dir / name).unlink(missing_ok=True)
            logger.info(f"[WebUI] 上传被拒绝: 原因={exc.message}")
            raise
        except BaseException:
            for name in saved:
                (self.upload_dir / name).unlink(missing_ok=True)
            raise

    async def _read_upload(self, upload: Any) -> bytes:
        maximum = (
            max(
                int(getattr(self.config, "webui_upload_max_mb", 20)),
                1,
            )
            * 1024
            * 1024
        )
        content_length = getattr(upload, "content_length", None)
        if content_length is not None:
            try:
                if int(content_length) > maximum:
                    raise StudioServiceError("上传文件超过大小限制")
            except (TypeError, ValueError):
                pass
        data = bytearray()
        while len(data) <= maximum:
            chunk = await upload.read(min(_CHUNK_SIZE, maximum + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        if len(data) > maximum:
            raise StudioServiceError("上传文件超过大小限制")
        return bytes(data)

    @staticmethod
    async def _close_uploads(files: list[Any]) -> None:
        for upload in files:
            try:
                await upload.close()
            except Exception:
                pass

    def _acquire_uploads(self, names: list[str]) -> frozenset[str]:
        leased = frozenset(names)
        with self._upload_file_lock:
            root = self.upload_dir.resolve()
            for name in leased:
                path = (self.upload_dir / name).resolve()
                if path.parent != root or not path.is_file():
                    raise StudioServiceError(f"参考图片不存在: {name}", status_code=404)
            for name in leased:
                self._upload_ref_counts[name] = self._upload_ref_counts.get(name, 0) + 1
        return leased

    def _release_uploads(self, names: frozenset[str]) -> None:
        with self._upload_file_lock:
            for name in names:
                remaining = self._upload_ref_counts.get(name, 0) - 1
                if remaining > 0:
                    self._upload_ref_counts[name] = remaining
                else:
                    self._upload_ref_counts.pop(name, None)

    def _cleanup_uploads_sync(self) -> None:
        with self._upload_file_lock:
            if not self.upload_dir.is_dir():
                return
            cutoff = time.time() - timedelta(hours=_UPLOAD_EXPIRE_HOURS).total_seconds()
            for path in self.upload_dir.iterdir():
                if path.name in self._upload_ref_counts:
                    continue
                try:
                    if path.is_file() and path.stat().st_mtime < cutoff:
                        path.unlink(missing_ok=True)
                except OSError:
                    continue

    def _enforce_upload_quota_sync(self, protected: set[str]) -> None:
        with self._upload_file_lock:
            files = sorted(
                (path for path in self.upload_dir.iterdir() if path.is_file()),
                key=lambda path: path.stat().st_mtime,
            )
            total = sum(path.stat().st_size for path in files)
            for path in files:
                if total <= _UPLOAD_QUOTA_BYTES:
                    break
                if path.name in protected or path.name in self._upload_ref_counts:
                    continue
                size = path.stat().st_size
                path.unlink(missing_ok=True)
                total -= size
            if total > _UPLOAD_QUOTA_BYTES:
                raise StudioServiceError("上传暂存目录已达到容量上限", status_code=507)

    def gallery_file(self, name: str) -> Path:
        if not isinstance(name, str) or not _SAFE_FILE_NAME.fullmatch(name):
            raise StudioServiceError("非法图片文件名")
        root = self.gallery_dir.resolve()
        path = (self.gallery_dir / name).resolve()
        if path.parent != root:
            raise StudioServiceError("非法图片文件名")
        if not path.is_file():
            raise StudioServiceError("图片不存在或已清理", status_code=404)
        return path

    async def gallery_image_base64(
        self,
        name: str,
        *,
        thumbnail: bool = False,
    ) -> dict[str, Any]:
        async with self._gallery_lock:
            payload = await asyncio.to_thread(
                self._gallery_image_base64_sync, name, thumbnail
            )
            if thumbnail:
                await self._enforce_gallery_quota_locked({name})
            return payload

    def _gallery_image_base64_sync(
        self,
        name: str,
        thumbnail: bool,
    ) -> dict[str, Any]:
        with self.tracker.gallery_lock:
            return self._gallery_image_base64_locked(name, thumbnail)

    def _gallery_image_base64_locked(
        self, name: str, thumbnail: bool
    ) -> dict[str, Any]:
        path = self.gallery_file(name)
        preview = False
        if thumbnail:
            raw = self._thumbnail_bytes(path)
            mime_type = (
                "image/svg+xml" if path.suffix.lower() == ".svg" else "image/jpeg"
            )
            limit = _THUMBNAIL_B64_MAX_BYTES
            error_message = "缩略图响应超过 2MB 限制"
        else:
            limit = _ORIGINAL_B64_MAX_BYTES
            error_message = "原图响应超过 8MB 限制，请使用下载功能"
            try:
                with path.open("rb") as stream:
                    raw = stream.read(limit // 4 * 3 + 1)
            except OSError as exc:
                raise StudioServiceError(
                    "图片读取失败",
                    status_code=500,
                ) from exc
            mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            if ((len(raw) + 2) // 3) * 4 > limit:
                raw = self._preview_bytes(path)
                mime_type = (
                    "image/svg+xml" if path.suffix.lower() == ".svg" else "image/jpeg"
                )
                preview = True

        if ((len(raw) + 2) // 3) * 4 > limit:
            raise StudioServiceError(error_message, status_code=413)
        encoded = base64.b64encode(raw).decode("ascii")
        if len(encoded) > limit:
            raise StudioServiceError(error_message, status_code=413)
        return {"mime": mime_type, "b64": encoded, "preview": preview}

    @staticmethod
    def _preview_bytes(source: Path) -> bytes:
        """在内存中压缩大图；下载与归档始终使用原文件。"""
        try:
            if source.suffix.lower() == ".svg":
                # SVG 无位图压缩路径，返回原件由上层按大小限制判定
                return source.read_bytes()
            with Image.open(source) as original:
                image = ImageOps.exif_transpose(original)
                image.thumbnail((2048, 2048))
                if "A" in image.getbands() or "transparency" in image.info:
                    rgba = image.convert("RGBA")
                    image = Image.new("RGB", rgba.size, "white")
                    image.paste(rgba, mask=rgba.getchannel("A"))
                else:
                    image = image.convert("RGB")
                # 少数高细节图片仍可能超限，继续缩小到可传输尺寸。
                for edge in (2048, 1536, 1024, 512):
                    image.thumbnail((edge, edge))
                    output = io.BytesIO()
                    image.save(output, format="JPEG", quality=85)
                    data = output.getvalue()
                    if ((len(data) + 2) // 3) * 4 <= _ORIGINAL_B64_MAX_BYTES:
                        return data
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise StudioServiceError(
                "图片内容无法生成压缩预览", status_code=422
            ) from exc
        raise StudioServiceError("压缩预览超过显示限制，请下载查看", status_code=413)

    def _thumbnail_bytes(self, source: Path) -> bytes:
        try:
            source_stat = source.stat()
        except OSError as exc:
            raise StudioServiceError("图片不存在或已清理", status_code=404) from exc

        cache_dir = self.gallery_dir / ".thumbs"
        cache_path = cache_dir / f"{source.name}.jpg"
        if cache_dir.is_symlink() or cache_path.is_symlink():
            raise StudioServiceError("非法缩略图缓存路径", status_code=400)
        try:
            cache_stat = cache_path.stat()
            if cache_stat.st_mtime_ns == source_stat.st_mtime_ns:
                cached = cache_path.read_bytes()
                if cached:
                    return cached
        except OSError:
            pass

        try:
            if source.suffix.lower() == ".svg":
                # SVG 无位图缩略图，直接返回原件
                return source.read_bytes()
            source_bytes = source.read_bytes()
        except OSError as exc:
            raise StudioServiceError("图片读取失败", status_code=500) from exc
        image = cv2.imdecode(
            np.frombuffer(source_bytes, dtype=np.uint8),
            cv2.IMREAD_UNCHANGED,
        )
        if image is None or image.size == 0:
            raise StudioServiceError("图片内容无法生成缩略图", status_code=422)
        if image.ndim == 3 and image.shape[2] == 4:
            image = cv2.cvtColor(image, cv2.COLOR_BGRA2BGR)
        height, width = image.shape[:2]
        longest = max(height, width)
        if longest > _THUMBNAIL_MAX_EDGE:
            scale = _THUMBNAIL_MAX_EDGE / longest
            image = cv2.resize(
                image,
                (max(round(width * scale), 1), max(round(height * scale), 1)),
                interpolation=cv2.INTER_AREA,
            )
        try:
            encoded_ok, encoded = cv2.imencode(
                ".jpg",
                image,
                [cv2.IMWRITE_JPEG_QUALITY, _THUMBNAIL_JPEG_QUALITY],
            )
        except cv2.error as exc:
            raise StudioServiceError(
                "图片内容无法生成缩略图",
                status_code=422,
            ) from exc
        if not encoded_ok:
            raise StudioServiceError("图片内容无法生成缩略图", status_code=422)
        data = encoded.tobytes()

        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            self._write_atomic(cache_path, data)
            os.utime(
                cache_path,
                ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns),
            )
        except OSError as exc:
            logger.warning(f"[WebUI] 缩略图缓存写入失败 {source.name}: {exc}")
        return data

    def capabilities(self) -> dict[str, Any]:
        # 扁平候选列表：一条启用配置 = 一个可选项（含未入轮询表的条目），
        # 前端一个下拉直接选「供应商+模型」，不做供应商级联去重。
        models = []
        for index, candidate in enumerate(self._all_candidates()):
            name = str(getattr(candidate, "api_type", "") or "")
            if not name:
                continue
            capability = candidate_capability(candidate)
            descriptors = capability.get("parameters") or {}
            parameters = {}
            for key, descriptor in descriptors.items():
                if key not in {
                    "resolution",
                    "aspect_ratio",
                    "image_count",
                    "negative_prompt",
                    "watermark",
                    "quality",
                    "seed",
                }:
                    continue
                parameters[key] = {
                    allowed_key: descriptor[allowed_key]
                    for allowed_key in ("type", "enum", "minimum", "maximum")
                    if allowed_key in descriptor
                }
            models.append(
                {
                    "id": str(getattr(candidate, "id", "") or f"candidate-{index}"),
                    "candidate_id": str(
                        getattr(candidate, "id", "") or f"candidate-{index}"
                    ),
                    "max_reference_images": candidate_reference_limit(candidate),
                    "native_max_reference_images": native_reference_limit(candidate),
                    "generation_fields": generation_fields(candidate),
                    "provider": name,
                    "provider_display": _DISPLAY_NAMES.get(name, name),
                    "model": str(getattr(candidate, "model", "") or ""),
                    "model_alias": str(getattr(candidate, "model_alias", "") or "")
                    or None,
                    "resolutions": list(
                        (descriptors.get("resolution") or {}).get("enum") or []
                    ),
                    "aspect_ratios": list(
                        (descriptors.get("aspect_ratio") or {}).get("enum") or []
                    ),
                    "parameters": parameters,
                }
            )
        logger.debug(f"[WebUI] capabilities 计算完成: 模型数={len(models)}")
        return {
            "models": models,
            "limits": {
                "batch_total_budget": max(
                    int(getattr(self.config, "webui_batch_total_budget", 40)), 1
                ),
                "upload_max_mb": max(
                    int(getattr(self.config, "webui_upload_max_mb", 20)), 1
                ),
                "batch_max_tasks": max(
                    int(getattr(self.config, "batch_max_tasks", 20)), 1
                ),
            },
        }

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        async with self._admission_lock:
            with self._upload_file_lock:
                self._upload_ref_counts.clear()
