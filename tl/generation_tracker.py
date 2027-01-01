"""图像生成任务追踪、持久化与 SSE 扇出。"""

from __future__ import annotations

import asyncio
import base64
import copy
import io
import json
import os
import re
import threading
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from astrbot.api import logger

from .api.reference_pipeline import SOURCE_URL_MAX_ITEMS, select_persistent_source_urls
from .core.errors import redact_artifact_reference, redact_text, redact_url
from .studio_parameters import clean_history_settings

TERMINAL_STATUSES = {
    "succeeded",
    "partial_success",
    "failed",
    "interrupted",
}
_KNOWN_SOURCES = {"command", "llm_tool", "llm_batch", "webui", "plugin", "keyword"}
_SAFE_FILE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
_PARAM_KEYS = (
    "resolution",
    "aspect_ratio",
    "provider",
    "model",
    "candidate_id",
    "image_count",
    "quality",
    "output_format",
    "seed",
    "negative_prompt",
    "generation_settings",
    "template_id",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: datetime | None = None) -> str:
    return (value or _now()).isoformat()


def _bounded_text(value: Any, limit: int) -> str:
    try:
        return str(value or "")[:limit]
    except Exception:
        return ""


def _positive_int(value: Any, default: int = 1) -> int:
    try:
        return max(int(value), 1)
    except (TypeError, ValueError):
        return default


def _parse_timestamp(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


@dataclass(frozen=True)
class TrackingContext:
    source: str
    parent_job_id: str | None = None
    item_name: str | None = None
    managed_externally: bool = False


_TRACKING_CONTEXT: ContextVar[TrackingContext | None] = ContextVar(
    "gemini_image_generation_tracking_context",
    default=None,
)


@contextmanager
def tracking_context(
    source: str,
    parent_job_id: str | None = None,
    item_name: str | None = None,
    *,
    managed_externally: bool = False,
) -> Iterator[TrackingContext]:
    """在当前异步调用链中传播任务来源和父子关系。"""
    current = _TRACKING_CONTEXT.get()
    value = TrackingContext(
        source=source if source in _KNOWN_SOURCES else "command",
        managed_externally=managed_externally,
        parent_job_id=_bounded_text(
            parent_job_id
            if parent_job_id is not None
            else getattr(current, "parent_job_id", None),
            128,
        )
        or None,
        item_name=_bounded_text(
            item_name if item_name is not None else getattr(current, "item_name", None),
            64,
        )
        or None,
    )
    token = _TRACKING_CONTEXT.set(value)
    try:
        yield value
    finally:
        _TRACKING_CONTEXT.reset(token)


def current_tracking_context() -> TrackingContext | None:
    return _TRACKING_CONTEXT.get()


def _event_value(event: Any, method_name: str) -> Any:
    try:
        method = getattr(event, method_name, None)
        return method() if callable(method) else None
    except Exception:
        return None


def requester_from_event(event: Any) -> dict[str, str]:
    """从不同平台事件中尽力提取最小化的请求者元数据。"""
    try:
        message_obj = getattr(event, "message_obj", None)
    except Exception:
        message_obj = None

    user_id = _event_value(event, "get_sender_id")
    user_name = _event_value(event, "get_sender_name")
    group_id = _event_value(event, "get_group_id")

    if message_obj is not None:
        try:
            user_id = user_id or getattr(message_obj, "sender_id", None)
            group_id = group_id or getattr(message_obj, "group_id", None)
            sender = getattr(message_obj, "sender", None)
            if sender is not None and not user_name:
                user_name = (
                    getattr(sender, "card", None)
                    or getattr(sender, "nickname", None)
                    or getattr(sender, "name", None)
                )
        except Exception:
            pass

    message_type = _event_value(event, "get_message_type")
    chat_type = {
        "GroupMessage": "group",
        "FriendMessage": "private",
    }.get(getattr(message_type, "value", message_type), "unknown")
    if chat_type == "unknown" and group_id:
        chat_type = "group"

    try:
        umo = getattr(event, "unified_msg_origin", None)
    except Exception:
        umo = None
    payload = {
        "user_id": _bounded_text(user_id, 128),
        "user_name": _bounded_text(user_name, 200),
        "group_id": _bounded_text(group_id, 128),
        "chat_type": chat_type,
    }
    umo_text = _bounded_text(umo, 1024)
    if umo_text:
        payload["umo"] = umo_text
    return payload


def without_session_origin(value: Any) -> Any:
    """去掉对外结果里的会话标识。内部记录仍保留 ``umo``。"""

    if isinstance(value, dict):
        return {
            key: without_session_origin(item)
            for key, item in value.items()
            if key != "umo"
        }
    if isinstance(value, list):
        return [without_session_origin(item) for item in value]
    return value


async def record_generation_success(
    tracker: Any,
    job_id: str | None,
    *,
    image_urls: list[str] | None,
    image_paths: list[str] | None,
    text_content: str | None,
    stats: dict[str, Any],
    archive_images_fn: Any = None,
    candidate_id: Any = None,
    candidate_ids: dict[str, str | None] | None = None,
    completion_policy: str | None = None,
    requested_images: int | None = None,
    generation_error: str | None = None,
    archive_timeout_seconds: float | None = None,
) -> None:
    """入口共享的记录完成路径：归档 → succeeded/partial_success → 失败降级。

    行为与 ImageGenerator 旧实现一致：归档不完整只降级部分成功；无图且
    无文本直接记失败；任一步异常转为 tracker.fail，不影响结果返回。
    """

    if not job_id or tracker is None:
        return
    delivered = list(
        dict.fromkeys(
            str(item) for item in (image_urls or []) + (image_paths or []) if item
        )
    )
    try:
        image_files: list[str] = []
        archive_failed = False
        archive_note = ""
        archive_attempted = bool(delivered) and archive_images_fn is not None
        if archive_attempted and archive_images_fn is not None:
            try:
                archive_options = {"candidate_id": candidate_id, "job_id": job_id}
                if candidate_ids:
                    archive_options["candidate_ids"] = candidate_ids
                if archive_timeout_seconds is not None and archive_timeout_seconds > 0:
                    loop = asyncio.get_running_loop()
                    async with asyncio.timeout_at(
                        loop.time() + float(archive_timeout_seconds)
                    ):
                        image_files = await archive_images_fn(
                            image_urls, image_paths, **archive_options
                        )
                else:
                    image_files = await archive_images_fn(
                        image_urls, image_paths, **archive_options
                    )
            except Exception as archive_error:
                archive_failed = True
                # 图片仍按原始来源发送，归档失败只降级为部分成功。
                archive_note = (
                    f"{type(archive_error).__name__}: {archive_error}".strip()
                )
                logger.warning(
                    f"[生成追踪] 归档异常，不影响结果发送: {archive_note or '无详细信息'}"
                )
                recorded_images = (tracker.get(job_id) or {}).get("images")
                if recorded_images:
                    image_files = list(recorded_images)
        if archive_attempted and len(image_files) < len(delivered):
            archive_note = f"画廊归档不完整（{len(image_files)}/{len(delivered)}）" + (
                f"：{archive_note}" if archive_note else ""
            )
        source_urls = [
            item for item in delivered if item.startswith(("http://", "https://"))
        ]
        if completion_policy == "studio":
            target = max(int(requested_images or len(delivered) or 1), 1)
            if not image_files:
                await tracker.fail(
                    job_id,
                    error=generation_error or "生成结果归档失败",
                )
                if source_urls:
                    await tracker.update(job_id, source_urls=source_urls, stats=stats)
                return
            status = "succeeded" if len(image_files) >= target else "partial_success"
            if not archive_failed:
                image_files = image_files[:target]
        else:
            if not delivered and not text_content:
                await tracker.fail(job_id, error="供应商未返回图片或文本内容")
                logger.debug(f"[生成追踪] 失败: job_id={job_id}, 原因=无图片或文本内容")
                return
            # 有图看归档完整性（未接归档函数视为成功）；只有文本按部分成功记录，
            # 同时保住两个入口旧路径的可观测行为。
            if delivered and (
                archive_images_fn is None or len(image_files) >= len(delivered)
            ):
                status = "succeeded"
            else:
                status = "partial_success"
        await tracker.complete(
            job_id,
            image_files=image_files,
            text_content=text_content,
            stats=stats,
            status=status,
            source_urls=source_urls,
        )
        if generation_error or archive_note:
            update = getattr(tracker, "update", None)
            if update is not None:
                try:
                    await update(job_id, error=generation_error or archive_note)
                except Exception:
                    pass
        logger.debug(
            f"[生成追踪] 完成: job_id={job_id}, 状态={status}, "
            f"归档张数={len(image_files)}/{len(delivered)}, "
            f"供应商={stats.get('successful_provider') or stats.get('provider') or '未记录'}, "
            f"模型={stats.get('successful_model') or stats.get('model') or '未记录'}"
        )
    except Exception as exc:
        logger.warning(
            f"[生成追踪] 完成记录失败，不影响结果返回: {type(exc).__name__}: {exc}"
        )
        try:
            await tracker.fail(job_id, error=f"结果记录失败: {exc}")
            logger.debug(
                f"[生成追踪] 转为失败: job_id={job_id}, 异常类型={type(exc).__name__}"
            )
        except Exception:
            pass


class ReferenceImageUnavailableError(ValueError):
    """输入参考图已被删除或正在清理，任务尚未创建。"""


class GenerationTracker:
    """维护可恢复的生成记录，并向多个 SSE 订阅者广播快照。"""

    def __init__(
        self,
        data_dir: str | Path,
        max_records: int,
        *,
        enabled: bool = True,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / "generation_history.json"
        self.gallery_dir = self.data_dir / "gallery"
        self.max_records = max(int(max_records), 1)
        self.enabled = bool(enabled)
        self.gallery_lock = threading.RLock()
        self._reference_leases: dict[str, set[str]] = {}
        self._pending_image_deletions: set[str] = set()
        self._lock = asyncio.Lock()
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._closed = False
        self._reference_lookup: Callable[[str], Path | None] | None = None
        self._extra_protected_fn: Callable[[], set[str]] | None = None
        self._jobs = self._load_jobs() if self.enabled else {}
        changed_records = self._mark_running_interrupted()
        pruned = self._prune_locked()
        if self.enabled and (changed_records or pruned):
            self._save_sync()

    @staticmethod
    def _snapshot(value: Any) -> Any:
        return copy.deepcopy(value)

    def _load_jobs(self) -> dict[str, dict[str, Any]]:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            jobs = payload.get("jobs") if isinstance(payload, dict) else None
            if not isinstance(jobs, list):
                raise ValueError("jobs 字段不是列表")
        except FileNotFoundError:
            return {}
        except Exception as exc:
            self._backup_corrupt_history()
            logger.warning(f"[生成历史] 历史文件损坏，已从空记录恢复: {exc}")
            return {}

        records: dict[str, dict[str, Any]] = {}
        for record in jobs:
            if not isinstance(record, dict):
                continue
            job_id = str(record.get("job_id") or "").strip()
            if job_id:
                record["shared"] = record.get("shared") is True
                if not record["shared"] or not isinstance(record.get("shared_at"), str):
                    record["shared_at"] = None
                record["source_images"] = self._clean_source_images(
                    record.get("source_images")
                )
                records[job_id] = record
        # 老版本只保存子任务的 parent_job_id，分页前先补齐父记录标记。
        for record in records.values():
            parent = records.get(str(record.get("parent_job_id") or ""))
            if parent is not None:
                parent["batch_parent"] = True
        return records

    def _backup_corrupt_history(self) -> None:
        if not self.path.exists():
            return
        stamp = _now().strftime("%Y%m%dT%H%M%S%fZ")
        backup = self.path.with_name(f"{self.path.name}.corrupt-{stamp}")
        try:
            os.replace(self.path, backup)
        except OSError as exc:
            logger.warning(f"[生成历史] 损坏文件备份失败: {exc}")

    def _save_sync(self) -> None:
        if not self.enabled:
            return
        self.data_dir.mkdir(parents=True, exist_ok=True)
        temp_path = self.path.with_suffix(".json.tmp")
        payload = json.dumps(
            {"version": 1, "jobs": list(self._jobs.values())},
            ensure_ascii=False,
            indent=2,
        )
        temp_path.write_text(payload, encoding="utf-8")
        os.replace(temp_path, self.path)

    async def _save(self) -> None:
        if not self.enabled:
            return
        write = asyncio.ensure_future(asyncio.to_thread(self._save_sync))
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            # 取消后仍等写盘线程真正结束再释放外层锁；后续取消只命中新的 shield 包装层，不传导给 write。
            while not write.done():
                try:
                    await asyncio.shield(write)
                except asyncio.CancelledError:
                    continue
            write.result()
            raise

    def import_legacy(self, records: list[dict[str, Any]]) -> int:
        """启动时批量补录历史图片记录（同步、仅在初始化期调用）。

        以记录内图片文件名去重，已存在的文件不重复建档。
        """
        if not self.enabled or not records:
            return 0
        known_images = {
            str(name)
            for record in self._jobs.values()
            for name in (record.get("images") or [])
        }
        imported = 0
        for record in records:
            images = [str(name) for name in (record.get("images") or [])]
            if not images or any(name in known_images for name in images):
                continue
            job_id = str(record.get("job_id") or "").strip()
            if not job_id or job_id in self._jobs:
                continue
            self._jobs[job_id] = record
            known_images.update(images)
            imported += 1
        if imported:
            self._prune_locked()
            self._save_sync()
        return imported

    def _mark_running_interrupted(self) -> list[dict[str, Any]]:
        changed: list[dict[str, Any]] = []
        finished_at = _timestamp()
        for record in self._jobs.values():
            if record.get("status") not in {"queued", "running"}:
                continue
            record["status"] = "interrupted"
            record["finished_at"] = finished_at
            record["error"] = "插件重启，生成任务已中断"
            record["duration_ms"] = self._duration_ms(record, finished_at)
            changed.append(record)
        return changed

    @staticmethod
    def _group_id(record: dict[str, Any]) -> str:
        return str(record.get("parent_job_id") or record.get("job_id") or "")

    def protected_reference_names(self) -> set[str]:
        with self.gallery_lock:
            leased = (
                set().union(*self._reference_leases.values())
                if self._reference_leases
                else set()
            )
        extra = self._extra_protected_fn() if self._extra_protected_fn else set()
        return leased | set(extra)

    def _release_reference_lease(self, job_id: str) -> None:
        with self.gallery_lock:
            self._reference_leases.pop(job_id, None)

    def _prune_locked(self) -> list[dict[str, Any]]:
        removed: list[dict[str, Any]] = []
        if len(self._jobs) <= self.max_records:
            return removed

        groups: dict[str, list[dict[str, Any]]] = {}
        for record in self._jobs.values():
            groups.setdefault(self._group_id(record), []).append(record)

        ordered_groups = sorted(
            groups.values(),
            key=lambda group: str(group[0].get("created_at") or ""),
        )
        protected = self.protected_reference_names()
        for group in ordered_groups:
            if len(self._jobs) <= self.max_records:
                break
            if any(record.get("status") in {"queued", "running"} for record in group):
                continue
            if protected.intersection(
                name for record in group for name in record.get("images") or []
            ):
                continue
            for record in group:
                removed_record = self._jobs.pop(str(record.get("job_id")), None)
                if removed_record is not None:
                    removed.append(removed_record)
        if removed:
            names = {
                str(name) for record in removed for name in (record.get("images") or [])
            }
            cleaned = self._delete_gallery_files(names)
            logger.info(
                f"[生成历史] 历史淘汰: 淘汰记录数={len(removed)}, "
                f"清理图片数={cleaned}, 记录总数={len(self._jobs)}"
            )
        return removed

    @staticmethod
    def _clean_params(params: Any) -> dict[str, Any]:
        source = params if isinstance(params, dict) else {}
        cleaned = {key: source.get(key) for key in _PARAM_KEYS}
        cleaned["image_count"] = _positive_int(cleaned.get("image_count"), 1)
        for key in (
            "resolution",
            "aspect_ratio",
            "provider",
            "model",
            "candidate_id",
            "quality",
            "template_id",
        ):
            value = cleaned.get(key)
            cleaned[key] = _bounded_text(value, 128) or None
        seed = cleaned["seed"]
        cleaned["seed"] = seed if type(seed) is int else None
        cleaned["negative_prompt"] = (
            _bounded_text(cleaned["negative_prompt"], 500) or None
        )
        cleaned["generation_settings"] = clean_history_settings(
            cleaned["generation_settings"]
        )
        return cleaned

    @staticmethod
    def _clean_requester(requester: Any) -> dict[str, str]:
        source = requester if isinstance(requester, dict) else {}
        group_id = _bounded_text(source.get("group_id"), 128)
        chat_type = _bounded_text(source.get("chat_type"), 32)
        if chat_type not in {"group", "private"}:
            chat_type = "group" if group_id else "unknown"
        return {
            "user_id": _bounded_text(source.get("user_id"), 128),
            "user_name": _bounded_text(source.get("user_name"), 200),
            "group_id": group_id,
            "chat_type": chat_type,
            **(
                {"umo": _bounded_text(source["umo"], 1024)} if source.get("umo") else {}
            ),
        }

    @staticmethod
    def _clean_stats(stats: Any) -> dict[str, Any]:
        source = stats if isinstance(stats, dict) else {}
        try:
            retry_count = max(int(source.get("retry_count") or 0), 0)
        except (TypeError, ValueError):
            retry_count = 0
        cleaned = {
            "provider": _bounded_text(
                source.get("provider") or source.get("successful_provider"), 128
            ),
            "model": _bounded_text(
                source.get("model") or source.get("successful_model"), 256
            ),
            "alias": _bounded_text(
                source.get("alias") or source.get("successful_model_alias"), 128
            ),
            "retry_count": retry_count,
        }
        candidate_id = _bounded_text(
            source.get("successful_candidate_id") or source.get("candidate_id"), 128
        )
        if candidate_id:
            cleaned["candidate_id"] = candidate_id
        return cleaned

    @staticmethod
    def clean_source_urls(value: Any) -> list[str]:
        """只保留可能长期有效的 http(s) 源链接，委托共享管道过滤。"""
        cleaned: list[str] = []
        for item in select_persistent_source_urls(value):
            try:
                cleaned.append(redact_artifact_reference(item))
            except ValueError as exc:
                logger.warning(
                    "[生成追踪] 源 URL 脱敏限制，已移除 query: url=%s error=%s",
                    redact_url(item),
                    type(exc).__name__,
                )
                cleaned.append(redact_url(item))
        return cleaned

    @classmethod
    def _clean_source_images(cls, value: Any) -> list[dict[str, str | None]]:
        cleaned: list[dict[str, str | None]] = []
        seen: set[str] = set()
        for item in value if isinstance(value, list) else ():
            if not isinstance(item, dict):
                continue
            urls = cls.clean_source_urls([item.get("url")])
            image = item.get("image")
            if not urls:
                continue
            if image is not None and not cls._clean_images([image]):
                continue
            url = urls[0]
            if url in seen:
                continue
            seen.add(url)
            cleaned.append(
                {
                    "url": url,
                    "image": image,
                    "candidate_id": _bounded_text(item.get("candidate_id"), 128)
                    or None,
                }
            )
            if len(cleaned) >= SOURCE_URL_MAX_ITEMS:
                break
        return cleaned

    async def begin(
        self,
        *,
        source: str,
        prompt: str,
        params: dict[str, Any],
        requester: dict[str, Any],
        parent_job_id: str | None = None,
        item_name: str | None = None,
        requested_images: int = 1,
        caller: dict[str, str] | None = None,
        reference_names: list[str] | None = None,
        batch_parent: bool = False,
        job_id: str | None = None,
    ) -> dict[str, Any]:
        if self._closed:
            raise RuntimeError("生成追踪器已关闭")
        if job_id is not None and (
            not isinstance(job_id, str)
            or not job_id
            or len(job_id) > 128
            or not _SAFE_FILE_NAME.fullmatch(job_id)
        ):
            raise ValueError(
                "job_id 必须是非空字符串（字母数字与 _. - ，长度不超过 128）"
            )
        async with self._lock:
            if job_id is None:
                job_id = f"job-{uuid.uuid4().hex[:12]}"
            elif job_id in self._jobs:
                raise ValueError(f"job_id 已存在: {job_id}")
            record = {
                "job_id": job_id,
                "parent_job_id": _bounded_text(parent_job_id, 128) or None,
                "item_name": _bounded_text(item_name, 64) or None,
                "source": source if source in _KNOWN_SOURCES else "command",
                "caller": {
                    "plugin_id": _bounded_text((caller or {}).get("plugin_id"), 128),
                    "plugin_name": _bounded_text(
                        (caller or {}).get("plugin_name"), 200
                    ),
                },
                "status": "running",
                "prompt": _bounded_text(prompt, 2000),
                "params": self._clean_params(params),
                "requester": self._clean_requester(requester),
                "reference_names": list(
                    dict.fromkeys(self._clean_images(reference_names))
                ),
                "created_at": _timestamp(),
                "finished_at": None,
                "duration_ms": 0,
                "requested_images": _positive_int(requested_images, 1),
                "generated_images": 0,
                "images": [],
                "source_urls": [],
                "batch_parent": bool(batch_parent),
                "source_images": [],
                "text_content": "",
                "error": None,
                "stats": self._clean_stats({}),
                "shared": False,
                "shared_at": None,
            }
            with self.gallery_lock:
                names = set(record["reference_names"])
                if any(
                    self.gallery_image_path(name) is None
                    and self._external_reference_path(name) is None
                    for name in names
                ):
                    raise ReferenceImageUnavailableError(
                        "参考图片不存在或正在清理，请重新选择"
                    )
                if names:
                    self._reference_leases[job_id] = names
                self._jobs[job_id] = record
                parent = self._jobs.get(record["parent_job_id"])
                if parent is not None:
                    parent["batch_parent"] = True
            self._prune_locked()
            await self._save()
            self._broadcast(record)
            params_summary = record["params"]
            logger.debug(
                f"[生成历史] 开始记录: job_id={job_id}, 状态=无->running, "
                f"来源={record['source']}, 目标张数={record['requested_images']}, "
                f"供应商={params_summary.get('provider') or '未指定'}, "
                f"模型={params_summary.get('model') or '未指定'}, "
                f"prompt={_bounded_text(prompt, 30)!r}, 记录总数={len(self._jobs)}"
            )
            return self._snapshot(record)

    async def preview(
        self, job_id: str, image_base64: str, output_format: str = "png"
    ) -> None:
        """Broadcast a bounded raster thumbnail without persisting a partial result."""
        if not isinstance(image_base64, str) or len(image_base64) > 48 * 1024 * 1024:
            return

        def thumbnail():
            from PIL import Image

            raw = base64.b64decode(image_base64, validate=True)
            with Image.open(io.BytesIO(raw)) as image:
                image.thumbnail((512, 512))
                converted = image.convert("RGBA")
                output = io.BytesIO()
                converted.save(output, format="PNG")
            return (
                "data:image/png;base64," + base64.b64encode(output.getvalue()).decode()
            )

        try:
            preview = await asyncio.to_thread(thumbnail)
        except Exception as exc:
            logger.warning(
                f"[生成预览] 无法读取部分图片，继续等待完整结果: {type(exc).__name__}"
            )
            return
        async with self._lock:
            record = self._jobs.get(str(job_id))
            if record is not None and record.get("status") == "running":
                self._broadcast({**record, "preview": preview})

    async def update(self, job_id: str, **changes: Any) -> None:
        async with self._lock:
            record = self._jobs.get(str(job_id))
            if record is None:
                return
            allowed = {
                "status",
                "images",
                "generated_images",
                "requested_images",
                "text_content",
                "error",
                "stats",
                "source_images",
                "source_urls",
                "callback_status",
            }
            for key, value in changes.items():
                if key not in allowed:
                    continue
                if key in {"generated_images", "requested_images"}:
                    try:
                        record[key] = max(int(value), 0)
                    except (TypeError, ValueError):
                        continue
                elif key == "text_content":
                    record[key] = _bounded_text(value, 500)
                elif key == "error":
                    record[key] = _bounded_text(value, 1000) or None
                elif key == "stats":
                    record[key] = self._clean_stats(value)
                elif key == "images":
                    record[key] = self._clean_images(value)
                elif key == "source_urls":
                    record[key] = self.clean_source_urls(value)
                elif key == "source_images":
                    record[key] = self._clean_source_images(value)
                elif key == "callback_status":
                    record[key] = _bounded_text(value, 32)
                elif key == "status" and value in TERMINAL_STATUSES | {
                    "queued",
                    "running",
                }:
                    record[key] = value
            if record.get("status") in TERMINAL_STATUSES:
                finished_at = str(record.get("finished_at") or _timestamp())
                record["finished_at"] = finished_at
                record["duration_ms"] = self._duration_ms(record, finished_at)
                self._release_reference_lease(job_id)
            self._prune_locked()
            await self._save()
            self._broadcast(record)

    async def complete(
        self,
        job_id: str,
        *,
        image_files: list[str],
        text_content: str | None,
        stats: dict[str, Any],
        status: str = "succeeded",
        source_urls: list[str] | None = None,
        source_images: list[dict[str, Any]] | None = None,
    ) -> None:
        if status not in {"succeeded", "partial_success"}:
            status = "succeeded"
        async with self._lock:
            record = self._jobs.get(str(job_id))
            if record is None:
                return
            previous_status = str(record.get("status") or "未知")
            images = self._clean_images(image_files)
            finished_at = _timestamp()
            record.update(
                {
                    "status": status,
                    "finished_at": finished_at,
                    "duration_ms": self._duration_ms(record, finished_at),
                    "generated_images": len(images),
                    "images": images,
                    "source_urls": self.clean_source_urls(source_urls),
                    "text_content": _bounded_text(text_content, 500),
                    "error": None,
                    "stats": self._clean_stats(stats),
                }
            )
            if source_images is not None:
                record["source_images"] = self._clean_source_images(source_images)
            # 工作台可能截断返回张数，不能用已舍弃的文件名覆盖其他图片。
            for entry in record.get("source_images", []):
                if entry["image"] not in images:
                    entry["image"] = None
            self._release_reference_lease(job_id)
            self._prune_locked()
            await self._save()
            self._broadcast(record)
            logger.debug(
                f"[生成历史] 完成记录: job_id={job_id}, "
                f"状态={previous_status}->{status}, 产出张数={len(images)}, "
                f"记录总数={len(self._jobs)}"
            )

    async def fail(self, job_id: str, *, error: Any) -> None:
        async with self._lock:
            record = self._jobs.get(str(job_id))
            if record is None:
                return
            previous_status = str(record.get("status") or "未知")
            finished_at = _timestamp()
            record.update(
                {
                    "status": "failed",
                    "finished_at": finished_at,
                    "duration_ms": self._duration_ms(record, finished_at),
                    "error": _bounded_text(error, 1000) or "生成失败",
                }
            )
            self._release_reference_lease(job_id)
            self._prune_locked()
            await self._save()
            self._broadcast(record)
            logger.debug(
                f"[生成历史] 失败记录: job_id={job_id}, "
                f"来源={record.get('source') or '未知'}, "
                f"状态={previous_status}->failed, "
                f"原因={redact_text(record.get('error'))[:240]}, "
                f"记录总数={len(self._jobs)}"
            )

    async def set_shared(
        self, job_id: str, shared: bool, *, user_id: str, umo: str
    ) -> dict[str, Any]:
        """只允许请求者本人修改共享状态。"""

        if type(shared) is not bool:
            raise ValueError("shared 必须是布尔值")
        owner_id = str(user_id or "").strip()
        owner_umo = str(umo or "").strip()
        if not owner_id or not owner_umo:
            raise ValueError("只有请求者本人可以修改共享状态")
        async with self._lock:
            record = self._jobs.get(str(job_id or ""))
            if record is None:
                raise ValueError("生成记录不存在")
            requester = record.get("requester") or {}
            if (
                str(requester.get("user_id") or "") != owner_id
                or str(requester.get("umo") or "") != owner_umo
            ):
                raise ValueError("只有请求者本人可以修改共享状态")
            if record.get("status") not in {
                "succeeded",
                "partial_success",
            } or not record.get("images"):
                raise ValueError("只有已完成且有图片的记录可以共享")
            record["shared"] = shared
            record["shared_at"] = _timestamp() if shared else None
            self._prune_locked()
            await self._save()
            self._broadcast(record)
            return self._snapshot(record)

    @asynccontextmanager
    async def edit_archive(self, job_id: str) -> AsyncIterator[dict[str, Any]]:
        """下载完成后锁定最新记录，只提交本次归档修改的图片及其来源。"""
        async with self._lock:
            record = self._jobs.get(job_id)
            if self._closed or record is None:
                raise ReferenceImageUnavailableError("生成记录已删除或插件已关闭")
            edited = self._snapshot(record)
            yield edited
            if edited != record:
                edited["generated_images"] = len(edited["images"])
                edited["source_images"] = self._clean_source_images(
                    edited["source_images"]
                )
                self._jobs[job_id] = edited
                try:
                    await self._save()
                except OSError:
                    self._jobs[job_id] = record
                    raise
            self._broadcast(edited)

    def gallery_image_path(self, name: str) -> Path | None:
        """画廊里仍可引用的图片。待删除、越出目录或不存在时返回空。"""

        if not isinstance(name, str) or not _SAFE_FILE_NAME.fullmatch(name):
            return None
        with self.gallery_lock:
            if name in self._pending_image_deletions:
                return None
            root = self.gallery_dir.resolve()
            path = (self.gallery_dir / name).resolve()
            if path.parent != root or not path.is_file():
                return None
            return path

    def set_reference_lookup(self, lookup: Callable[[str], Path | None] | None) -> None:
        """注入画廊之外的参考图可用性探测；参考图库与画廊共享命名空间。"""
        self._reference_lookup = lookup

    def set_extra_protected_fn(self, fn: Callable[[], set[str]] | None) -> None:
        """注入额外受保护图片名（如关键词绑定素材），淘汰时跳过。"""
        self._extra_protected_fn = fn

    def _external_reference_path(self, name: str) -> Path | None:
        if self._reference_lookup is None:
            return None
        try:
            return self._reference_lookup(name)
        except Exception:
            return None

    def _rename_image_name_locked(self, old_name: str, new_name: str) -> int:
        """历史句柄跟随文件晋升改名；images、reference_names 与 source_images 一并替换。"""
        renamed = 0
        for record in self._jobs.values():
            touched = False
            for key in ("images", "reference_names"):
                values = record.get(key) or []
                if old_name in values:
                    record[key] = [
                        new_name if name == old_name else name for name in values
                    ]
                    touched = True
            source_images = record.get("source_images") or []
            for item in source_images:
                if isinstance(item, dict) and item.get("image") == old_name:
                    item["image"] = new_name
                    touched = True
            if touched:
                renamed += 1
        return renamed

    async def rename_image_name(self, old_name: str, new_name: str) -> int:
        """运行期改写：持锁改写、异步落盘并通知 SSE 订阅端刷新。"""
        async with self._lock:
            renamed = self._rename_image_name_locked(old_name, new_name)
            if renamed:
                await self._save()
        if renamed:
            self._broadcast_event({"type": "resync"})
        return renamed

    def rename_image_name_sync(self, old_name: str, new_name: str) -> int:
        """初始化期对账用的同步变体；此时事件循环尚未承载任务。"""
        renamed = self._rename_image_name_locked(old_name, new_name)
        if renamed:
            self._save_sync()
        return renamed

    async def image_used_by_records(self, name: str) -> bool:
        """历史记录（生成图或参考图脉络）是否仍引用该文件名。"""
        async with self._lock:
            for record in self._jobs.values():
                if name in (record.get("images") or []) or name in (
                    record.get("reference_names") or []
                ):
                    return True
        return False

    @staticmethod
    def _duration_ms(record: dict[str, Any], finished_at: Any) -> int:
        created = _parse_timestamp(record.get("created_at"))
        finished = _parse_timestamp(finished_at)
        if created is None or finished is None:
            return 0
        return max(int((finished - created).total_seconds() * 1000), 0)

    def active_and_recent(self, hours: int = 24) -> list[dict[str, Any]]:
        cutoff = _now() - timedelta(hours=max(int(hours), 1))
        records = []
        for record in self._jobs.values():
            if record.get("status") in {"queued", "running"}:
                records.append(record)
                continue
            finished = _parse_timestamp(
                record.get("finished_at") or record.get("created_at")
            )
            if finished is not None and finished >= cutoff:
                records.append(record)
        records.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
        return self._snapshot(records)

    def records_snapshot(self) -> list[dict[str, Any]]:
        return self._snapshot(list(self._jobs.values()))

    def query_history(
        self,
        *,
        page: int,
        size: int,
        keyword: str,
        source: str,
        group_id: str,
        user_id: str,
        plugin_id: str = "",
    ) -> dict[str, Any]:
        page = min(max(int(page), 1), 100)
        size = min(max(int(size), 1), 100)
        keyword = _bounded_text(keyword, 100).casefold()
        source = _bounded_text(source, 32)
        group_id = _bounded_text(group_id, 128)
        user_id = _bounded_text(user_id, 128)
        records = []
        for record in self._jobs.values():
            if record.get("status") == "failed":
                continue
            requester = record.get("requester") or {}
            caller = record.get("caller") or {}
            if plugin_id and caller.get("plugin_id") != plugin_id:
                continue
            if source and record.get("source") != source:
                continue
            if group_id and str(requester.get("group_id") or "") != group_id:
                continue
            if user_id and str(requester.get("user_id") or "") != user_id:
                continue
            if keyword:
                haystack = "\n".join(
                    str(value or "")
                    for value in (
                        record.get("prompt"),
                        record.get("item_name"),
                        requester.get("user_name"),
                        record.get("error"),
                        caller.get("plugin_id"),
                        caller.get("plugin_name"),
                    )
                ).casefold()
                if keyword not in haystack:
                    continue
            records.append(record)
        records.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
        total = len(records)
        start = (page - 1) * size
        return {
            "items": self._snapshot(records[start : start + size]),
            "page": page,
            "size": size,
            "total": total,
        }

    def get(self, job_id: str) -> dict[str, Any] | None:
        record = self._jobs.get(str(job_id))
        return self._snapshot(record) if record is not None else None

    async def delete(self, job_ids: list[str]) -> dict[str, Any]:
        deleted: list[str] = []
        failed: list[dict[str, str]] = []
        files: set[str] = set()
        async with self._lock:
            for raw_job_id in job_ids:
                job_id = str(raw_job_id or "").strip()
                if not job_id:
                    continue
                targets = [
                    record
                    for record in self._jobs.values()
                    if record.get("job_id") == job_id
                    or record.get("parent_job_id") == job_id
                ]
                targets = [
                    record
                    for record in targets
                    if str(record.get("job_id")) not in deleted
                ]
                if not targets:
                    failed.append({"job_id": job_id, "error": "记录不存在"})
                    continue
                if any(
                    record.get("status") in {"queued", "running"} for record in targets
                ):
                    failed.append({"job_id": job_id, "error": "运行中的任务不能删除"})
                    continue
                with self.gallery_lock:
                    output_names = {
                        str(name)
                        for record in targets
                        for name in record.get("images") or []
                    }
                    if output_names & self.protected_reference_names():
                        failed.append(
                            {
                                "job_id": job_id,
                                "error": "图片正被运行中的任务用作参考图，暂时不能删除",
                            }
                        )
                        continue
                    self._pending_image_deletions.update(output_names)
                    for record in targets:
                        record_id = str(record.get("job_id"))
                        self._jobs.pop(record_id, None)
                        deleted.append(record_id)
                    files.update(output_names)
            await self._save()
            if deleted:
                self._broadcast_event({"type": "resync"})

        await asyncio.to_thread(self._delete_gallery_files, files)
        return {"deleted": deleted, "failed": failed}

    @staticmethod
    def _clean_images(values: Any) -> list[str]:
        return [
            name
            for name in (values or [])
            if isinstance(name, str)
            and name not in {".", ".."}
            and _SAFE_FILE_NAME.fullmatch(name)
        ]

    def _delete_gallery_files(self, names: set[str]) -> int:
        with self.gallery_lock:
            try:
                return self._delete_gallery_files_locked(names)
            finally:
                self._pending_image_deletions.difference_update(names)

    def _delete_gallery_files_locked(self, names: set[str]) -> int:
        gallery_root = self.gallery_dir.resolve()
        protected = self.protected_reference_names()
        deleted = 0
        for name in names - protected:
            if not _SAFE_FILE_NAME.fullmatch(name):
                continue
            target = (self.gallery_dir / name).resolve()
            if target.parent != gallery_root:
                continue
            try:
                existed = target.exists()
                target.unlink(missing_ok=True)
                if existed:
                    deleted += 1
                thumbnail = self.gallery_dir / ".thumbs" / f"{name}.jpg"
                if thumbnail.parent.resolve() == gallery_root / ".thumbs":
                    thumbnail.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning(
                    f"[生成历史] 删除 gallery 文件失败: 原因={redact_text(str(exc))[:240]}"
                )
        return deleted

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=200)
        self._subscribers.add(queue)
        logger.debug(f"[WebUI] SSE 订阅已建立: 当前订阅数={len(self._subscribers)}")
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)
        logger.debug(f"[WebUI] SSE 订阅已移除: 当前订阅数={len(self._subscribers)}")

    def _broadcast(self, record: dict[str, Any]) -> None:
        self._broadcast_event({"type": "job", "data": self._snapshot(record)})

    def _broadcast_event(self, event: dict[str, Any]) -> None:
        if event.get("type") == "resync":
            logger.debug(
                f"[WebUI] SSE resync 已触发: 当前订阅数={len(self._subscribers)}"
            )
        for queue in tuple(self._subscribers):
            if queue.full():
                logger.debug(
                    "[WebUI] SSE 队列已满，触发 resync: "
                    f"当前订阅数={len(self._subscribers)}"
                )
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    queue.put_nowait({"type": "resync"})
                except asyncio.QueueFull:
                    pass
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(self._snapshot(event))
            except asyncio.QueueFull:
                pass

    async def close(self) -> None:
        async with self._lock:
            if self._closed:
                return
            self._closed = True
            changed = self._mark_running_interrupted()
            with self.gallery_lock:
                self._reference_leases.clear()
            await self._save()
            for record in changed:
                self._broadcast(record)
            self._broadcast_event({"type": "resync"})
            self._subscribers.clear()
