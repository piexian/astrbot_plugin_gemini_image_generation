"""
AstrBot Gemini 图像生成插件主文件
支持 Google 官方 API 和 OpenAI 兼容格式 API，提供生图和改图功能，支持智能头像参考

本文件只负责业务流程编排，具体实现委托给 tl/ 下的各模块
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from contextlib import aclosing
from pathlib import Path
from typing import Any

import yaml
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image as AstrImage
from astrbot.api.message_components import Node, Plain
from astrbot.api.star import Context, Star
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

from .service_protocol import ImageGenerationProtocol
from .tl import (
    AvatarHandler,
    ConfigLoader,
    ImageGenerator,
    ImageHandler,
    KeyManager,
    MessageSender,
    RateLimiter,
    VisionHandler,
    create_zip,
    ensure_font_downloaded,
    get_template_path,
    render_local_pillow,
    render_text,
    resolve_split_source_to_path,
    split_image,
)
from .tl.api_types import ApiRequestConfig
from .tl.background_notify import (
    ForegroundStopped,
    _event_stopped,
    cancel_unsettled_job,
    wait_foreground_job,
)
from .tl.background_tasks import BackgroundTaskManager
from .tl.commands import generation, quick
from .tl.commands.routing import command_prompt, parse_generation_route
from .tl.core.errors import (
    CoreError,
    QueueFullError,
    QuotaExceededError,
    ServiceClosedError,
    redact_text,
)
from .tl.core.stack import build_generation_stack
from .tl.core.states import JobState
from .tl.generation_errors import api_failure_message
from .tl.generation_scheduler import GenerationScheduler
from .tl.generation_tracker import (
    GenerationTracker,
    requester_from_event,
)
from .tl.keyword_media import KeywordMediaService
from .tl.keyword_trigger import KeywordTriggerService
from .tl.llm_query_tools import GeminiImageLookupTool, GeminiImageShareTool
from .tl.llm_tools import GeminiImageBatchTool, GeminiImageGenerationTool
from .tl.plugin_config import max_configured_reference_images
from .tl.plugin_service import ImageGenerationService
from .tl.prompt_templates import PromptTemplateStore, render_template
from .tl.provider_application import ProviderApplication
from .tl.provider_capabilities import select_candidates
from .tl.provider_runtime import ProviderRuntime, provider_operation
from .tl.reference_image import REFERENCE_IMAGE_CACHE_DIR
from .tl.reference_library import ReferenceLibrary, ReferenceLibraryError
from .tl.tl_api import APIClient
from .tl.tl_utils import format_error_message, set_image_cache_max_size_mb
from .tl.tool_permission import ensure_admin_default_tool_permission
from .tl.v2_admission import (
    CompositeAdmissionLimiter,
    LegacyFifoLimiter,
    RateLimiterQuota,
    StudioAdmissionLimiter,
)
from .tl.v2_bridge import (
    apply_result_to_config as v2_apply_result_to_config,
)
from .tl.v2_bridge import (
    command_request as v2_command_request,
)
from .tl.v2_bridge import (
    split_artifacts as v2_split_artifacts,
)
from .tl.v2_bridge import (
    v2_failure_message,
    v2_failure_text,
)
from .tl.v2_tracking import TrackerProjection
from .tl.web_studio_service import WebStudioService


class GeminiImageGenerationPlugin(Star):
    """Gemini 图像生成插件主类 - 仅负责业务流程编排"""

    def __init__(self, context: Context, config: dict[str, Any]):
        super().__init__(context)
        self.raw_config = config
        self.configuration_lock = asyncio.Lock()
        self.provider_runtime = ProviderRuntime(self._provider_jobs_busy)
        self._provider_application = ProviderApplication(self)

        # 读取版本号
        self.version = self._load_version()

        # 初始化状态
        self.api_client: APIClient | None = None
        # v2 调度器：首次使用时装配并常驻。
        self._v2_service = None
        self.llm_image_tool: GeminiImageGenerationTool | None = None
        self.llm_batch_tool: GeminiImageBatchTool | None = None
        self.llm_lookup_tool: GeminiImageLookupTool | None = None
        self.llm_share_tool: GeminiImageShareTool | None = None

        # 获取插件数据目录
        self._plugin_data_dir = os.path.join(
            get_astrbot_plugin_data_path(),
            "astrbot_plugin_gemini_image_generation",
        )

        # 清理旧版本留在插件数据目录的缓存（现已迁移到 AstrBot 临时目录）
        self._cleanup_legacy_cache_dirs()

        # 加载配置（传入数据目录用于备份）
        self.cfg = ConfigLoader(config or {}, data_dir=self._plugin_data_dir).load()
        self.generation_scheduler = GenerationScheduler(
            self.cfg.generation_max_concurrency, self.cfg.generation_max_queue_size
        )
        self._public_service = ImageGenerationService(self)
        # 生成图保留区的容量上限（写图时按需清理）
        set_image_cache_max_size_mb(self.cfg.image_cache_max_size_mb)
        self.background_task_manager = BackgroundTaskManager(
            self._plugin_data_dir,
            retention_hours=self.cfg.background_task_retention_hours,
        )
        self.generation_tracker = GenerationTracker(
            self._plugin_data_dir,
            self.cfg.webui_history_max_records,
            enabled=self.cfg.webui_history_enabled,
        )
        self.prompt_templates = PromptTemplateStore(self._plugin_data_dir)
        self.reference_library = ReferenceLibrary(
            self._plugin_data_dir,
            validate_fn=WebStudioService._validate_image_bytes,
        )
        self.keyword_media = KeywordMediaService(
            library=self.reference_library,
            tracker=self.generation_tracker,
            data_dir=self._plugin_data_dir,
            files_root=os.path.join(self._plugin_data_dir, "files"),
            validate_fn=WebStudioService._validate_image_bytes,
            proxy_fn=lambda: self.cfg.proxy,
        )
        self.generation_tracker.set_extra_protected_fn(
            self.keyword_media.protected_names
        )
        self.web_studio_service = WebStudioService(
            self.api_client,
            self.generation_tracker,
            self.cfg,
            self._plugin_data_dir,
            v2_service_provider=self._ensure_v2_service,
            reference_library=self.reference_library,
        )
        try:
            self.web_studio_service.import_legacy_images()
        except Exception as e:
            logger.warning(
                f"[WebUI] 历史生成图纳入画廊失败（不影响启动）: {redact_text(str(e))[:240]}"
            )
        self.generation_tracker.set_reference_lookup(
            self.web_studio_service.library_reference_path
        )
        try:
            self.web_studio_service.reconcile_reference_promotions()
        except Exception as e:
            logger.warning(
                f"[WebUI] 参考图晋升对账失败（不影响启动）: {redact_text(str(e))[:240]}"
            )
        self.keyword_trigger = KeywordTriggerService(
            self._resolve_keyword_ref,
            self._resolve_keyword_file,
            self.keyword_media.resolve_address,
        )
        self.keyword_trigger.refresh(self.cfg.keyword_trigger)
        self._keyword_media_task = asyncio.create_task(self._register_keyword_media())
        self._web_api = None
        self.studio_providers = None
        self.studio_templates = None
        self.studio_keywords = None
        self._web_routes: list[tuple[Any, ...]] = []
        self._web_closed = False

        # 初始化各功能模块
        self._init_modules()
        self.web_studio_service.rate_limiter = self.rate_limiter
        self.web_studio_service.provider_runtime = self.provider_runtime

        # 尝试加载 API 客户端（支持插件重载场景）
        self._provider_application.load_from_config(quiet=True)

        # 注册 LLM 工具
        self._register_llm_tools()

        # 插件重载不会再次触发 AstrBot 全局 loaded hook，因此必须在构造期注册。
        self._register_web_studio_routes()

    async def initialize(self) -> None:
        """在宿主初始化期间注册生图服务。"""
        self.context.service.provide((ImageGenerationProtocol, self._public_service))
        self._public_service.initialized()

    def _cleanup_legacy_cache_dirs(self):
        """清理旧版本插件数据目录下的缓存（已迁移到 AstrBot 临时目录）。

        只删除已知缓存子目录和已知前缀的缓存文件，避免误删用户自定义数据。
        """
        import shutil

        base = Path(self._plugin_data_dir)

        def _remove(target: Path):
            if not target.exists():
                return
            try:
                if target.is_dir():
                    shutil.rmtree(target, ignore_errors=True)
                else:
                    target.unlink(missing_ok=True)
                logger.debug(f"已清理旧缓存: {target}")
            except Exception as e:
                logger.debug(f"清理旧缓存 {target} 失败: {redact_text(str(e))[:240]}")

        def _rmdir_if_empty(directory: Path):
            try:
                directory.rmdir()  # 仅删除空目录
            except OSError:
                pass

        # images/ 下仅删除已知缓存：下载/头像缓存目录和帮助页渲染缓存。
        # 生成图（gemini_image_*/gemini_advanced_image_*）不再删除，
        # 由 WebStudioService.import_legacy_images 迁入 gallery 统一管理。
        images_dir = base / "images"
        if images_dir.is_dir():
            _remove(images_dir / "download_cache")
            _remove(images_dir / "avatar_cache")
            for file in images_dir.glob("help_*"):
                _remove(file)
            _rmdir_if_empty(images_dir)

        # temp/ 下仅删除已知临时文件前缀
        temp_dir = base / "temp"
        if temp_dir.is_dir():
            for pattern in ("cut_*", "gem_inline_*"):
                for file in temp_dir.glob(pattern):
                    _remove(file)
            _rmdir_if_empty(temp_dir)

        # split_output/ 整个目录均为插件生成的切图缓存，可直接移除
        _remove(base / "split_output")

    def _load_version(self) -> str:
        """从 metadata.yaml 读取版本号"""
        try:
            metadata_path = os.path.join(os.path.dirname(__file__), "metadata.yaml")
            with open(metadata_path, encoding="utf-8") as f:
                metadata = yaml.safe_load(f) or {}
                version = str(metadata.get("version", "")).strip()
                return version if version else "v1.0.0"
        except Exception:
            return "v1.0.0"

    def _init_modules(self):
        """初始化各功能处理模块"""
        # 限流器（使用 KV 存储持久化）
        self.rate_limiter = RateLimiter(
            self.cfg,
            get_kv=self.get_kv_data,
            put_kv=self.put_kv_data,
        )

        # Key 管理器（多 Key 轮换和每日限额）
        self.key_manager = KeyManager(
            self.cfg,
            get_kv=self.get_kv_data,
            put_kv=self.put_kv_data,
        )

        # 头像处理器
        self.avatar_handler = AvatarHandler(
            auto_avatar_reference=self.cfg.auto_avatar_reference,
            log_debug_fn=logger.debug,
        )

        # 图片处理器
        self.image_handler = ImageHandler(
            api_client=self.api_client,
            max_reference_images=self._max_configured_reference_images(),
            log_debug_fn=logger.debug,
        )

        # 消息发送器
        self.message_sender = MessageSender(
            enable_text_response=self._any_candidate_text_response_enabled(),
            max_inline_image_size_mb=self.cfg.max_inline_image_size_mb,
            napcat_stream_threshold_mb=self.cfg.napcat_stream_threshold_mb,
            show_duration_stats=self.cfg.show_duration_stats,
            show_retry_stats=self.cfg.show_retry_stats,
            show_token_usage_stats=self.cfg.show_token_usage_stats,
            log_debug_fn=logger.debug,
        )

        # 视觉处理器
        self.vision_handler = VisionHandler(
            context=self.context,
            api_client=self.api_client,
            vision_provider_id=self.cfg.vision_provider_id,
            vision_model=self.cfg.vision_model,
            enable_llm_crop=self.cfg.enable_llm_crop,
            sticker_bbox_rows=self.cfg.sticker_bbox_rows,
            sticker_bbox_cols=self.cfg.sticker_bbox_cols,
        )

        # 图像生成器
        self.image_generator = ImageGenerator(
            context=self.context,
            api_client=self.api_client,
            enable_smart_retry=self.cfg.enable_smart_retry,
            total_timeout=self.cfg.total_timeout,
            max_attempts_per_key=self.cfg.max_attempts_per_key,
            max_reference_images=self._max_configured_reference_images(),
            filter_valid_fn=self.image_handler.filter_valid_reference_images,
            tracker=self.generation_tracker,
            archive_images_fn=self.web_studio_service.archive_images,
            keyword_trigger=self.keyword_trigger,
        )

    def _update_modules_api_client(self):
        """更新各模块的 API 客户端和相关配置"""
        if self.api_client:
            self.image_handler.update_config(
                api_client=self.api_client,
                max_reference_images=self._max_configured_reference_images(),
            )
            self.message_sender.update_config(
                enable_text_response=self._any_candidate_text_response_enabled(),
                max_inline_image_size_mb=self.cfg.max_inline_image_size_mb,
                napcat_stream_threshold_mb=self.cfg.napcat_stream_threshold_mb,
                show_duration_stats=self.cfg.show_duration_stats,
                show_retry_stats=self.cfg.show_retry_stats,
                show_token_usage_stats=self.cfg.show_token_usage_stats,
            )
            self.vision_handler.update_config(api_client=self.api_client)
            # 同步更新 ImageGenerator 的全部相关配置
            self.image_generator.update_config(
                api_client=self.api_client,
                enable_smart_retry=self.cfg.enable_smart_retry,
                total_timeout=self.cfg.total_timeout,
                max_attempts_per_key=self.cfg.max_attempts_per_key,
                max_reference_images=self._max_configured_reference_images(),
            )
            self.web_studio_service.update_api_client(self.api_client)

    def _max_configured_reference_images(self) -> int:
        return max_configured_reference_images(
            getattr(self.cfg, "provider_candidates", None)
        )

    def _resolve_keyword_ref(self, ref_id: str) -> dict[str, Any] | None:
        """参考图库条目按 ID 解析为注入路径与标签；缺失返回 None。"""
        library = self.reference_library
        entry = library.get(ref_id) if library is not None else None
        if entry is None:
            return None
        try:
            path = library.file_path(entry["file"])
        except ReferenceLibraryError:
            return None
        return {"path": str(path), "label": entry.get("label") or ref_id}

    def _resolve_keyword_file(self, rel: str) -> dict[str, Any] | None:
        """上传绑定文件解析为配置 files 目录下的注入路径；缺失返回 None。"""
        root = Path(self._plugin_data_dir) / "files"
        path = (Path(self._plugin_data_dir) / rel).resolve()
        if not path.is_relative_to(root.resolve()) or not path.is_file():
            return None
        return {"path": str(path), "label": path.name}

    async def _register_keyword_media(self) -> None:
        """首载与热重载后摄入关键词绑定素材；失败只告警。"""
        try:
            trigger_cfg = self.cfg.keyword_trigger
            bindings = (
                trigger_cfg.get("bindings") if isinstance(trigger_cfg, dict) else None
            )
            await self.keyword_media.ensure_registered(bindings)
        except Exception as e:
            logger.warning(
                f"[关键词素材] 注册失败（不影响加载）: {redact_text(str(e))[:240]}"
            )

    def _keyword_notice(self, expansion: Any) -> str:
        """关键词注入的可读提示；全部顺利时返回空串。"""
        dropped = len(expansion.dropped)
        missing = sum(1 for item in expansion.refs if item.get("missing"))
        parts = []
        if dropped:
            parts.append(f"{dropped} 张超出参考图上限已丢弃")
        if missing:
            parts.append(f"{missing} 条参考图条目缺失已跳过")
        fragments_dropped = len(getattr(expansion, "dropped_fragments", []) or [])
        if fragments_dropped:
            parts.append(f"{fragments_dropped} 条提示词片段超总量上限未拼接")
        return f"⚠️ 关键词注入：{'；'.join(parts)}" if parts else ""

    def _any_candidate_text_response_enabled(self) -> bool:
        for candidate in getattr(self.cfg, "provider_candidates", []) or []:
            settings = getattr(candidate, "settings", None) or {}
            if settings.get("enable_text_response"):
                return True
        return False

    def _first_generation_candidate(self):
        candidates = getattr(self.cfg, "provider_candidates", []) or []
        return candidates[0] if candidates else None

    def _apply_openai_custom_size_runtime_defaults(self) -> None:
        return

    def _register_llm_tools(self):
        """注册 LLM 工具到 Context"""
        try:
            tool = GeminiImageGenerationTool(plugin=self)
            batch_tool = GeminiImageBatchTool(plugin=self)
            tool.refresh_from_plugin()
            batch_tool.refresh_from_plugin()
            lookup_tool = GeminiImageLookupTool(plugin=self)
            share_tool = GeminiImageShareTool(plugin=self)
            self.llm_image_tool = tool
            self.llm_batch_tool = batch_tool
            self.llm_lookup_tool = lookup_tool
            self.llm_share_tool = share_tool
            for registered_tool in (tool, batch_tool, lookup_tool, share_tool):
                self.context.add_llm_tools(registered_tool)
            if self.cfg.llm_tool_reference_path_mode == "global":
                ensure_admin_default_tool_permission(tool.name)
                ensure_admin_default_tool_permission(batch_tool.name)
            logger.debug("已注册生图、查询和共享 LLM 工具")
        except Exception as e:
            logger.warning(
                f"注册 LLM 工具失败: {redact_text(str(e))[:240]}，将使用装饰器方式"
            )

    def _provider_jobs_busy(self) -> bool:
        v2_service = getattr(self, "_v2_service", None)
        if v2_service is not None and v2_service.busy:
            return True
        scheduler = getattr(self, "generation_scheduler", None)
        if scheduler is not None and scheduler.busy:
            return True
        return any(
            record.get("status") == "running"
            for record in self.generation_tracker.active_and_recent()
        )

    def _register_web_studio_routes(self) -> None:
        try:
            from .tl.studio_keywords import StudioKeywordService
            from .tl.studio_limits import StudioLimitsService
            from .tl.studio_providers import ProviderConfigService
            from .tl.studio_templates import StudioTemplateService
            from .tl.web_api import WebStudioAPI

            self.studio_limits = StudioLimitsService(
                self.raw_config,
                self.cfg,
                self.rate_limiter,
                self.context,
                self._plugin_data_dir,
                config_lock=self.configuration_lock,
                is_closed=lambda: self._web_closed,
            )
            self.studio_keywords = StudioKeywordService(
                self.raw_config,
                self.cfg,
                self.reference_library,
                self.keyword_trigger,
                lambda: self._max_configured_reference_images(),
                self._plugin_data_dir,
                config_lock=self.configuration_lock,
                is_closed=lambda: self._web_closed,
                keyword_media=self.keyword_media,
            )
            self.studio_templates = StudioTemplateService(
                self.prompt_templates,
                self._plugin_data_dir,
                gallery_dir=self.web_studio_service.gallery_dir,
                hub_mode=self.cfg.template_hub_mode,
                hub_url=self.cfg.template_hub_url,
                hub_key=self.cfg.template_hub_key,
                raw_config=self.raw_config,
                config_lock=self.configuration_lock,
                is_closed=lambda: self._web_closed,
            )
            self.studio_providers = ProviderConfigService(
                self.raw_config,
                self.context,
                config_lock=self.configuration_lock,
                runtime=self.provider_runtime,
                prepare=self._provider_application.prepare,
                apply=self._provider_application.apply,
                restore=self._provider_application.restore,
            )
            self._web_api = WebStudioAPI(
                self.generation_tracker,
                self.web_studio_service,
                limits_service=self.studio_limits,
                keyword_service=self.studio_keywords,
                providers_service=self.studio_providers,
                templates_service=self.studio_templates,
                is_closed=lambda: self._web_closed,
            )
            self._web_routes = self._web_api.register(self.context)
            logger.info(f"[WebUI] 工作台路由注册完成: 路由数={len(self._web_routes)}")
        except Exception as e:
            logger.warning(
                f"[WebUI] 工作台路由注册失败，其他功能不受影响: {redact_text(str(e))[:240]}"
            )

    async def terminate(self):
        """插件卸载/重载时调用"""
        self._web_closed = True
        self.provider_runtime.closed = True
        # 素材任务可能仍在下载：先取消并等待协程退出，避免旧实例在重载后写盘。
        media_task = getattr(self, "_keyword_media_task", None)
        if media_task is not None and not media_task.done():
            media_task.cancel()
            await asyncio.gather(media_task, return_exceptions=True)
        await self._public_service.close()
        await self.generation_scheduler.close()
        if self.studio_providers is not None:
            await self.studio_providers.close()
        if getattr(self, "studio_templates", None) is not None:
            await self.studio_templates.close()
        # 已开始的配置事务先完成，避免关闭资源时仍在切换客户端。
        async with self.configuration_lock:
            pass
        try:
            await self.web_studio_service.close()
        except Exception as e:
            logger.warning(f"[WebUI] 关闭工作台服务失败: {redact_text(e)[:240]}")
        try:
            await self.reference_library.close()
        except Exception as e:
            logger.warning(f"[参考图库] 关闭参考图库失败: {redact_text(str(e))[:240]}")
        route_count = len(self._web_routes)
        try:
            if self._web_api is not None:
                self._web_api.unregister(self.context, self._web_routes)
            logger.info(f"[WebUI] 工作台路由注销完成: 路由数={route_count}")
        except Exception as e:
            logger.warning(f"[WebUI] 工作台路由注销失败: {redact_text(e)[:240]}")
        self._web_routes = []
        try:
            await self.background_task_manager.close()
        except Exception as e:
            logger.warning(f"关闭后台任务管理器失败: {redact_text(e)[:240]}")
        # v2 栈在后台任务之后、生成历史之前关闭：取消 v2 Job 时投影仍要写
        # tracker；并保持早于 legacy client，避免关闭期间仍有任务引用会话。
        v2_service = getattr(self, "_v2_service", None)
        if v2_service is not None:
            try:
                await v2_service.close()
            except Exception as e:
                logger.warning(f"[v2] 关闭调度器失败: {redact_text(str(e))[:240]}")
            self._v2_service = None
        try:
            await self.generation_tracker.close()
        except Exception as e:
            logger.warning(f"关闭生成历史追踪器失败: {redact_text(e)[:240]}")
        if self.api_client and hasattr(self.api_client, "close"):
            try:
                await self.api_client.close()
            except Exception as e:
                logger.warning(f"关闭 API 会话失败: {redact_text(e)[:240]}")
        try:
            await self.rate_limiter.close()
        except Exception as e:
            logger.warning(f"关闭限流器失败: {redact_text(e)[:240]}")
        logger.info("Gemini 图像生成插件已卸载")

    # ===== 配置和客户端管理 =====

    def _ensure_api_client(self, *, quiet: bool = False) -> bool:
        """确保 API 客户端已初始化"""
        if self.api_client:
            return True
        self._provider_application.load_from_config(quiet=quiet)
        if not self.api_client:
            if not quiet:
                logger.error("API 客户端仍未初始化，请检查插件 API 配置")
            return False
        return True

    def _ensure_v2_service(self):
        """装配并返回常驻 v2 GenerationService 单例。"""
        if self._v2_service is not None:
            return self._v2_service
        if not self._ensure_api_client():
            return None
        library = getattr(self, "reference_library", None)
        allowed_roots = [REFERENCE_IMAGE_CACHE_DIR]
        if library is not None:
            allowed_roots.append(library.directory)
        allowed_roots.append(os.path.join(self._plugin_data_dir, "files"))
        try:
            service = build_generation_stack(
                client=lambda: self.api_client,
                candidates=[{"provider": "legacy", "model": "auto"}],
                data_dir=os.path.join(self._plugin_data_dir, "v2"),
                allowed_local_roots=tuple(allowed_roots),
                # submit 准入：共享额度、WebUI 名额与 FIFO 生成队列由调度器统一预留。
                quota=RateLimiterQuota(lambda: self.rate_limiter),
                limiter=CompositeAdmissionLimiter(
                    StudioAdmissionLimiter(
                        lambda: getattr(self.cfg, "webui_max_concurrent_jobs", 2)
                    ),
                    LegacyFifoLimiter(lambda: self.generation_scheduler),
                ),
                observers=(
                    TrackerProjection(
                        self.generation_tracker,
                        self.web_studio_service.archive_images,
                    ),
                ),
            )
        except Exception as e:
            logger.error(
                f"[v2] 调度器装配失败: {redact_text(str(e))[:240]}",
                exc_info=True,
            )
            return None
        self._v2_service = service
        return service

    # ===== 事件处理 =====

    @filter.on_astrbot_loaded()
    async def on_astrbot_loaded(self):
        """AstrBot 完成初始化后加载插件 API 配置"""
        # 初始化时尝试加载
        self._provider_application.load_from_config(quiet=True)
        if self.llm_image_tool:
            self.llm_image_tool.refresh_from_plugin()
        if self.llm_batch_tool:
            self.llm_batch_tool.refresh_from_plugin()
        if self.cfg.help_render_mode == "local":
            asyncio.create_task(self._ensure_font_for_local_mode())

        if not self.api_client:
            self._provider_application.load_from_config()
            if self.llm_image_tool:
                self.llm_image_tool.refresh_from_plugin()
            if self.llm_batch_tool:
                self.llm_batch_tool.refresh_from_plugin()
        if self.api_client:
            logger.info("Gemini 图像生成插件已加载")
        else:
            logger.error("API 客户端未初始化，请检查插件 API 配置")

    async def _ensure_font_for_local_mode(self):
        """确保 local 渲染模式所需的字体已下载"""
        try:
            await ensure_font_downloaded(proxy=self.cfg.proxy)
        except Exception as e:
            logger.warning(f"字体下载任务异常: {redact_text(str(e))[:240]}")

    # ===== 核心业务方法 =====

    async def _check_command_generation_limit(
        self,
        event: AstrMessageEvent,
        *,
        requested_provider: str | None = None,
        requested_model: str | None = None,
        has_reference_images: bool = False,
    ) -> tuple[bool, str | None]:
        """命令入口的前置检查：群聊放行、API 客户端与路由能力。

        额度与队列准入统一由 v2 调度器在 submit 时扣减，入口不再重复计数。
        """
        if not self.rate_limiter.allows_group(event):
            return False, None
        if not self._ensure_api_client():
            return False, "❌ API 客户端未初始化，请检查插件供应商配置。"
        if not select_candidates(
            getattr(self.cfg, "provider_candidates", []) or [],
            provider=requested_provider,
            model=requested_model,
            has_reference_images=has_reference_images,
        ):
            return False, "❌ 没有匹配本次请求能力的供应商或模型"
        return True, None

    async def _quick_generate_image(
        self,
        event: AstrMessageEvent,
        prompt: str,
        use_avatar: bool = False,
        is_modification: bool = False,
        # 置 True 表示改图请求：参考图缺失时立即拦截；
        # 配合 preserve_reference_image_size 时保留原图尺寸。
        override_resolution: str | None = None,
        override_aspect_ratio: str | None = None,
        requested_provider: str | None = None,
        requested_model: str | None = None,
        template_id: str | None = None,
        keyword_match_text: str | None = None,
        keyword_explicit_text: str | None = None,
    ):
        """快捷图像生成：提交 v2 Job，等待终态后发送结果。"""
        redact_error = globals().get("redact_text")
        if redact_error is None:
            from tl.core.errors import redact_text as redact_error
        if not str(prompt or "").strip():
            yield event.plain_result("❌ 图像描述不能为空")
            return
        if not self._ensure_api_client():
            yield event.plain_result(
                "❌ API 客户端未初始化。\n"
                "🧐 可能原因：未在插件供应商配置中填写有效模型或密钥。\n"
                "✅ 建议：在 provider_settings.provider_overrides 中添加供应商条目并填写 api_keys 后重试。"
            )
            return
        service = self._ensure_v2_service()
        if service is None:
            yield event.plain_result("❌ 生成服务尚未初始化")
            return

        try:
            ref_images, avatars = await self.image_handler.fetch_images_from_event(
                event, include_at_avatars=use_avatar
            )

            all_ref_images: list[str] = []
            all_ref_images.extend(
                self.image_handler.filter_valid_reference_images(
                    ref_images, source="消息图片"
                )
            )
            if use_avatar:
                all_ref_images.extend(
                    self.image_handler.filter_valid_reference_images(
                        avatars, source="头像"
                    )
                )

            enhanced_prompt = prompt
            keyword_trigger = getattr(self, "keyword_trigger", None)
            if keyword_trigger is not None:
                remaining = max(
                    self._max_configured_reference_images() - len(all_ref_images),
                    0,
                )
                expansion = None
                if keyword_explicit_text is not None:
                    # 子指令显式展开：手动图与头像已占位后再吃剩余槽位
                    expansion = keyword_trigger.expand_explicit(
                        keyword_explicit_text, remaining
                    )
                    if expansion is None:
                        yield event.plain_result(
                            "没有命中任何关键词绑定；"
                            "/快速 关键词（不带参数）查看已配置绑定。"
                        )
                        return
                else:
                    # 自动匹配用模板渲染前的原始用户文本，不用渲染产物
                    expansion = keyword_trigger.expand_auto(
                        keyword_match_text or enhanced_prompt, remaining
                    )
                if expansion is not None:
                    all_ref_images.extend(keyword_trigger.expansion_paths(expansion))
                    if expansion.prompt_append:
                        enhanced_prompt = (
                            f"{enhanced_prompt}\n{expansion.prompt_append}"
                        )
                    notice = self._keyword_notice(expansion)
                    if notice:
                        yield event.plain_result(notice)
            is_modification_request = is_modification

            if is_modification_request and not all_ref_images:
                yield event.plain_result(
                    generation.no_reference_message(
                        "改图",
                        "请附上一张参考图片后再使用 /改图 指令。",
                    )
                )
                return

            allowed, limit_message = await self._check_command_generation_limit(
                event,
                requested_provider=requested_provider,
                requested_model=requested_model,
                has_reference_images=bool(all_ref_images),
            )
            if not allowed:
                if limit_message:
                    yield event.plain_result(limit_message)
                return

            effective_resolution = override_resolution
            effective_aspect_ratio = override_aspect_ratio
            suppress_resolution = False

            if (
                self.cfg.preserve_reference_image_size
                and is_modification_request
                and all_ref_images
            ):
                effective_resolution = None
                effective_aspect_ratio = None
                suppress_resolution = True
                logger.debug("[MODIFY_DEBUG] 保留参考图尺寸，不覆盖分辨率/比例")

            config = ApiRequestConfig(
                model="",
                prompt=enhanced_prompt,
                api_type="",
                api_base=None,
                resolution=effective_resolution,
                aspect_ratio=effective_aspect_ratio,
                suppress_resolution=suppress_resolution,
                reference_images=all_ref_images if all_ref_images else None,
                enable_smart_retry=self.cfg.enable_smart_retry,
                image_input_mode="force_base64",
                requested_provider=requested_provider,
                requested_model=requested_model,
            )

            # 额度与队列准入在 submit 内完成，拒绝提示必须先于"生成中"发出；
            # 内联参考图先经 prepare_references 落成短句柄，避免 base64 撞请求
            # 引用长度上限。
            deadline = self.cfg.total_timeout * 2
            v2_requester = requester_from_event(event)
            umo = getattr(event, "unified_msg_origin", None)
            if umo:
                v2_requester["umo"] = umo
            try:
                prepared_refs = await service.prepare_references(
                    all_ref_images, requester=v2_requester
                )
            except CoreError as error:
                yield event.plain_result(
                    v2_failure_text(
                        str(error.code),
                        error.message,
                        total_timeout=self.cfg.total_timeout,
                    )
                )
                return
            try:
                handle = await service.submit(
                    v2_command_request(
                        prompt=enhanced_prompt,
                        resolution=effective_resolution,
                        aspect_ratio=effective_aspect_ratio,
                        requested_provider=requested_provider,
                        requested_model=requested_model,
                        reference_images=prepared_refs,
                        requester=v2_requester,
                        deadline_seconds=deadline,
                        metadata={
                            "suppress_resolution": suppress_resolution,
                            "enable_smart_retry": self.cfg.enable_smart_retry,
                            "max_attempts_per_key": self.cfg.max_attempts_per_key,
                            "total_timeout": self.cfg.total_timeout,
                            "quota": {"cost": 1},
                            "template_id": template_id,
                        },
                    ),
                    admission={"event": event},
                )
            except QuotaExceededError as error:
                # 消息为空对应群名单不通过：静默不回复。
                if not error.details.get("silent"):
                    yield event.plain_result(error.message)
                return
            except (QueueFullError, ServiceClosedError) as error:
                yield event.plain_result(format_error_message(error.message))
                return

            try:
                yield event.plain_result("🎨  生成中...")
            except (asyncio.CancelledError, GeneratorExit):
                # Job 已在上面提交：未落地则取消生成，已落地则保留记录。
                await cancel_unsettled_job(service, handle.job_id)
                raise

            api_start = time.perf_counter()
            # 等待上限由调度器给出（deadline 之外还容纳观察者钩子时间）；
            # 前台收到停止或取消时，未落地立即取消，已落地保留记录并停止发送。
            try:
                job_result = await wait_foreground_job(
                    event,
                    service,
                    handle.job_id,
                    timeout=service.result_wait_timeout(deadline),
                )
            except ForegroundStopped:
                return
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                await cancel_unsettled_job(service, handle.job_id)
                yield event.plain_result(
                    api_failure_message(
                        message="生成等待超时",
                        status_code=None,
                        error_type="timeout",
                        total_timeout=self.cfg.total_timeout,
                    )
                )
                return
            if _event_stopped(event):
                return
            if (
                job_result.state not in (JobState.SUCCEEDED, JobState.PARTIAL)
                or job_result.result is None
            ):
                yield event.plain_result(
                    v2_failure_message(job_result, total_timeout=self.cfg.total_timeout)
                )
                return
            v2_result = job_result.result
            image_urls, image_paths = v2_split_artifacts(v2_result.artifacts)
            text_content = v2_result.text
            thought_signature = None
            v2_apply_result_to_config(config, v2_result)
            api_duration = time.perf_counter() - api_start

            send_start = time.perf_counter()
            await self.message_sender.send_results_with_stream_retry(
                event=event,
                image_urls=image_urls,
                image_paths=image_paths,
                text_content=text_content,
                thought_signature=thought_signature,
                scene="快捷生成",
            )
            send_duration = time.perf_counter() - send_start
            if _event_stopped(event):
                return

            async for res in self.message_sender.send_api_duration(
                event,
                api_duration,
                send_duration,
                retry_count=config.retry_count,
                retry_note=config.retry_note,
                token_usage=config.token_usage,
                provider=config.successful_provider,
                model=config.successful_model,
                model_alias=config.successful_model_alias,
            ):
                yield res

        except Exception as e:
            logger.error(f"快捷生成失败: {redact_error(str(e))[:240]}", exc_info=True)
            yield event.plain_result(format_error_message(e))

    @filter.command("生图")
    @provider_operation("command")
    async def generate_image(self, event: AstrMessageEvent, prompt: str):
        """生图指令"""
        async with aclosing(generation.generate_image(self, event, prompt)) as results:
            async for result in results:
                yield result

    @filter.command_group("快速")
    def quick_mode_group(self):
        """快速模式指令组"""
        pass

    @quick_mode_group.command("关键词")
    async def quick_keyword(self, event: AstrMessageEvent, prompt: str = ""):
        """关键词快速模式：显式命中已配置的关键词绑定"""
        async with aclosing(quick.keyword_mode(self, event, prompt)) as results:
            async for result in results:
                yield result

    @quick_mode_group.command("头像")
    async def quick_avatar(self, event: AstrMessageEvent, prompt: str = ""):
        """头像快速模式 - 1K分辨率，1:1比例"""
        async with aclosing(
            quick.template_mode(self, event, prompt, "头像", "avatar")
        ) as results:
            async for result in results:
                yield result

    @quick_mode_group.command("海报")
    async def quick_poster(self, event: AstrMessageEvent, prompt: str = ""):
        """海报快速模式 - 2K分辨率，16:9比例"""
        async with aclosing(
            quick.template_mode(self, event, prompt, "海报", "poster")
        ) as results:
            async for result in results:
                yield result

    @quick_mode_group.command("壁纸")
    async def quick_wallpaper(self, event: AstrMessageEvent, prompt: str = ""):
        """壁纸快速模式 - 4K分辨率，16:9比例"""
        async with aclosing(
            quick.template_mode(self, event, prompt, "壁纸", "wallpaper")
        ) as results:
            async for result in results:
                yield result

    @quick_mode_group.command("卡片")
    async def quick_card(self, event: AstrMessageEvent, prompt: str = ""):
        """卡片快速模式 - 1K分辨率，3:2比例"""
        async with aclosing(
            quick.template_mode(self, event, prompt, "卡片", "card")
        ) as results:
            async for result in results:
                yield result

    @quick_mode_group.command("手机")
    async def quick_mobile(self, event: AstrMessageEvent, prompt: str = ""):
        """手机快速模式 - 2K分辨率，9:16比例"""
        async with aclosing(
            quick.template_mode(self, event, prompt, "手机", "mobile")
        ) as results:
            async for result in results:
                yield result

    @quick_mode_group.command("手办化")
    async def quick_figure(self, event: AstrMessageEvent, prompt: str = ""):
        """手办化快速模式 - 树脂收藏级手办效果"""
        async with aclosing(quick.figure_mode(self, event, prompt)) as results:
            async for result in results:
                yield result

    @quick_mode_group.command("表情包")
    @provider_operation("command")
    async def quick_sticker(self, event: AstrMessageEvent, prompt: str = ""):
        """表情包快速模式 - 4K分辨率，16:9比例，Q版LINE风格

        功能受配置文件控制：
        - enable_sticker_split: 是否自动切割图片
        - enable_sticker_zip: 是否打包发送（如果发送失败则使用合并转发）
        """
        if not self.rate_limiter.allows_group(event):
            return
        prompt = command_prompt(event.message_str, prompt, "快速", "表情包")
        prompt, requested_provider, requested_model = parse_generation_route(
            prompt, self.cfg.provider_candidates
        )
        yield event.plain_result("🎨 使用表情包模式生成图像...")

        use_avatar = await self.avatar_handler.should_use_avatar(event)
        (
            reference_images,
            avatar_reference,
        ) = await self.image_handler.fetch_images_from_event(
            event, include_at_avatars=use_avatar
        )
        valid_reference_images = self.image_handler.filter_valid_reference_images(
            reference_images, source="消息图片"
        )
        valid_avatar_reference = self.image_handler.filter_valid_reference_images(
            avatar_reference, source="头像"
        )

        stripped_prompt = (prompt or "").strip()
        simple_mode = stripped_prompt.startswith("简单")
        user_prompt = stripped_prompt[len("简单") :].strip() if simple_mode else prompt
        template = quick.quick_template(
            self, "sticker-simple" if simple_mode else "sticker"
        )

        if (
            template.reference == "required"
            and not valid_reference_images
            and not valid_avatar_reference
        ):
            yield event.plain_result(
                generation.no_reference_message(
                    "表情包",
                    "请附上一张清晰的角色参考图（如头像或原表情）后再试。",
                )
            )
            return

        sticker_resolution, sticker_aspect_ratio = quick.quick_dimensions(
            self, template, "sticker"
        )
        full_prompt = render_template(
            template,
            user_prompt,
            rows=self.cfg.sticker_grid_rows,
            cols=self.cfg.sticker_grid_cols,
        )

        if not self.cfg.enable_sticker_split:
            async with aclosing(
                self._quick_generate_image(
                    event,
                    full_prompt,
                    use_avatar,
                    override_resolution=sticker_resolution,
                    override_aspect_ratio=sticker_aspect_ratio,
                    requested_provider=requested_provider,
                    requested_model=requested_model,
                    template_id=template.id,
                )
            ) as results:
                async for result in results:
                    yield result
            return

        v2_service = self._ensure_v2_service()
        if v2_service is None:
            yield event.plain_result("❌ 生成服务尚未初始化")
            return
        allowed, limit_message = await self._check_command_generation_limit(
            event,
            requested_provider=requested_provider,
            requested_model=requested_model,
            has_reference_images=True,
        )
        if not allowed:
            if limit_message:
                yield event.plain_result(limit_message)
            return

        # 启用切割的表情包生成

        api_start_time = time.perf_counter()
        try:
            # 额度与队列准入在 submit 内完成，拒绝提示必须先于"生成中"发出。
            submission = await self.image_generator.submit_v2(
                event=event,
                v2_service=v2_service,
                prompt=full_prompt,
                keyword_match_text=prompt,
                reference_images=valid_reference_images,
                avatar_reference=valid_avatar_reference,
                override_resolution=sticker_resolution,
                override_aspect_ratio=sticker_aspect_ratio,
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
                # Job 已在上面提交：未落地则取消生成，已落地则保留记录。
                await cancel_unsettled_job(v2_service, submission.handle.job_id)
                raise

            try:
                success, result_data = await self.image_generator.wait_v2(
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

            image_urls, image_paths, text_content, thought_signature = result_data
            primary_image_path = next(
                (p for p in image_paths if p and Path(p).exists()), None
            )
            if not primary_image_path and image_urls:
                primary_image_path = image_urls[0]

            if not primary_image_path:
                yield event.plain_result(
                    "❌ 未获取到可用的表情源图。\n"
                    "🧐 可能原因：模型未返回图像或图像保存失败。\n"
                    "✅ 建议：检查日志后重试，或更换模型/提示词。"
                )
                return

            # 处理远程 URL
            primary_source = primary_image_path
            if primary_image_path.startswith(("http://", "https://")):
                try:
                    if self.api_client and hasattr(self.api_client, "_get_session"):
                        session = await self.api_client._get_session()
                        _, downloaded = await self.api_client._download_image(
                            primary_image_path, session, use_cache=False
                        )
                        if downloaded and Path(downloaded).exists():
                            primary_image_path = downloaded
                        else:
                            raise RuntimeError("下载结果为空")
                except Exception as e:
                    logger.warning(f"表情源图下载失败: {redact_text(str(e))[:240]}")
                    if _event_stopped(event):
                        return
                    yield event.plain_result(
                        "❌ 表情源图为远程链接，但下载到本地失败，无法切割。"
                    )
                    async for res in self.message_sender.safe_send(
                        event, event.image_result(primary_source)
                    ):
                        yield res
                    return

            # AI 识别网格
            ai_rows = None
            ai_cols = None
            if self.cfg.vision_provider_id:
                ai_res = await self.vision_handler.detect_grid_rows_cols(
                    primary_image_path
                )
                if ai_res:
                    ai_rows, ai_cols = ai_res

            if _event_stopped(event):
                return
            # 切割图片
            yield event.plain_result("✂️ 正在切割图片...")
            split_start_time = time.perf_counter()
            try:
                split_files: list[str] = []
                if self.cfg.enable_llm_crop:
                    split_files = await self.vision_handler.llm_detect_and_split(
                        primary_image_path
                    )
                    if not split_files:
                        split_files = await asyncio.to_thread(
                            split_image,
                            primary_image_path,
                            rows=6,
                            cols=4,
                            use_sticker_cutter=True,
                            ai_rows=ai_rows,
                            ai_cols=ai_cols,
                        )
                else:
                    split_files = await asyncio.to_thread(
                        split_image,
                        primary_image_path,
                        rows=6,
                        cols=4,
                        use_sticker_cutter=True,
                        ai_rows=ai_rows,
                        ai_cols=ai_cols,
                    )
                split_duration = time.perf_counter() - split_start_time
            except Exception as e:
                logger.error(f"切割图片时发生异常: {redact_text(e)[:240]}")
                split_files = []
                split_duration = time.perf_counter() - split_start_time

            if _event_stopped(event):
                return
            if not split_files:
                yield event.plain_result("❌ 图片切割失败，无法生成表情包切片。")
                async for res in self.message_sender.safe_send(
                    event, event.image_result(primary_image_path)
                ):
                    yield res
                return

            request_stats = self.image_generator.get_request_stats()
            stats_parts = [
                f"⏱️ API耗时 {api_duration:.1f}s",
                f"切割耗时 {split_duration:.1f}s",
            ]
            successful_provider = request_stats.get("successful_provider")
            successful_model = request_stats.get("successful_model")
            successful_alias = request_stats.get("successful_model_alias")
            if successful_provider:
                stats_parts.append(f"供应商 {successful_provider}")
            if successful_model:
                model_text = (
                    f"{successful_alias}（{successful_model}）"
                    if successful_alias
                    else str(successful_model)
                )
                stats_parts.append(f"模型 {model_text}")
            yield event.plain_result(" | ".join(stats_parts))

            # 发送结果
            sent_success = False
            if self.cfg.enable_sticker_zip:
                zip_path = await asyncio.to_thread(create_zip, split_files)
                if _event_stopped(event):
                    return
                if zip_path:
                    try:
                        from astrbot.api.message_components import File

                        file_comp = File(file=zip_path, name=os.path.basename(zip_path))
                        async for res in self.message_sender.safe_send(
                            event, event.chain_result([file_comp])
                        ):
                            yield res
                        sent_success = True
                        async for res in self.message_sender.safe_send(
                            event, event.image_result(primary_image_path)
                        ):
                            yield res
                    except Exception as e:
                        logger.warning(f"发送ZIP失败: {redact_text(str(e))[:240]}")
                        yield event.plain_result("⚠️ 压缩包发送失败，降级使用合并转发")
                        sent_success = False

            # 合并转发发送
            if not sent_success:
                if _event_stopped(event):
                    return
                node_content = []
                node_content.append(Plain("原图预览："))
                try:
                    node_content.append(AstrImage.fromFileSystem(primary_image_path))
                except Exception:
                    pass
                node_content.append(Plain("表情包切片："))
                node_content.append(
                    Plain('如果切图失败请尝试使用"切图 x x"手动指定行列')
                )
                for file_path in split_files:
                    try:
                        node_content.append(AstrImage.fromFileSystem(file_path))
                    except Exception:
                        node_content.append(Plain(f"[切片发送失败]: {file_path}"))

                sender_id = "0"
                try:
                    if hasattr(event, "message_obj") and event.message_obj:
                        sender_id = getattr(event.message_obj, "self_id", "0") or "0"
                except Exception:
                    pass
                node = Node(
                    uin=sender_id, name="Gemini表情包生成", content=node_content
                )
                yield event.chain_result([node])
        except Exception as e:
            logger.error(f"表情包生成失败: {redact_text(str(e))[:240]}", exc_info=True)
            yield event.plain_result(format_error_message(e))

    @filter.command("切图")
    @provider_operation("command")
    async def split_image_command(
        self, event: AstrMessageEvent, grid: str | None = None
    ):
        """对消息中的图片进行切割"""
        manual_cols: int | None = None
        manual_rows: int | None = None
        use_sticker_cutter = False
        grid_text = grid or ""

        if not grid_text:
            try:
                raw_msg = getattr(
                    getattr(event, "message_obj", None), "raw_message", ""
                )
                if isinstance(raw_msg, str):
                    grid_text = raw_msg
                elif isinstance(raw_msg, dict):
                    grid_text = str(raw_msg.get("message", "")) or str(raw_msg)
            except Exception:
                grid_text = ""

        def _parse_manual_grid(text: str) -> tuple[int | None, int | None]:
            cleaned = text or ""
            cmd_pos = cleaned.find("切图")
            if cmd_pos != -1:
                cleaned = cleaned[cmd_pos + len("切图") :]
            cleaned = re.sub(r"\\[CQ:[^\\]]+\\]", " ", cleaned)
            cleaned = cleaned.replace("[图片]", " ")
            cleaned = re.sub(r"\s+", " ", cleaned).strip()
            m = re.match(r"^(\d{1,2})\s*[xX*]\s*(\d{1,2})", cleaned)
            if not m:
                m = re.match(r"^(\d{1,2})\s+(\d{1,2})", cleaned)
            if not m:
                m = re.match(r"^(\d)(\d)$", cleaned)
            if m:
                c, r = int(m.group(1)), int(m.group(2))
                if c > 0 and r > 0:
                    return c, r
            return None, None

        if "吸附" in grid_text:
            use_sticker_cutter = True
            logger.info("检测到吸附关键词，优先使用自适应贴纸切分")

        if grid_text:
            try:
                manual_cols, manual_rows = _parse_manual_grid(grid_text)
            except Exception as e:
                logger.debug(f"切图网格参数处理异常: {redact_text(str(e))[:240]}")

        ref_images, _ = await self.image_handler.fetch_images_from_event(
            event, include_at_avatars=False
        )
        if not ref_images:
            yield event.plain_result("❌ 未找到可切割的图片。")
            return

        src = ref_images[0]
        local_path = await resolve_split_source_to_path(
            src,
            image_input_mode="force_base64",
            api_client=self.api_client,
            download_qq_image_fn=self.image_handler.download_qq_image,
            logger_obj=logger,
        )

        if not local_path:
            logger.warning(
                f"[切图] 源图解析为空: umo={getattr(event, 'unified_msg_origin', None)}"
            )
            yield event.plain_result("❌ 图片下载/解析失败，无法进行切割。")
            return

        # AI 识别网格
        ai_rows: int | None = None
        ai_cols: int | None = None
        ai_detected = False
        if (
            not (manual_cols and manual_rows)
            and not use_sticker_cutter
            and self.cfg.vision_provider_id
        ):
            ai_res = await self.vision_handler.detect_grid_rows_cols(local_path)
            if ai_res:
                ai_rows, ai_cols = ai_res
                ai_detected = True

        if manual_cols and manual_rows:
            yield event.plain_result(
                f"✂️ 按 {manual_cols}x{manual_rows} 网格切割图片..."
            )
        elif ai_detected and ai_rows and ai_cols:
            yield event.plain_result(
                f"🤖 AI 识别到 {ai_cols}x{ai_rows} 网格，优先切割..."
            )
        elif use_sticker_cutter:
            yield event.plain_result("✂️ 使用自适应贴纸切分算法切图...")
        else:
            yield event.plain_result("✂️ 正在使用自适应贴纸切分算法...")

        split_files: list[str] = []
        try:
            split_start_time = time.perf_counter()
            split_files = await asyncio.to_thread(
                split_image,
                local_path,
                rows=6,
                cols=4,
                manual_rows=manual_rows,
                manual_cols=manual_cols,
                use_sticker_cutter=use_sticker_cutter,
                ai_rows=ai_rows,
                ai_cols=ai_cols,
            )
            split_duration = time.perf_counter() - split_start_time
        except Exception as e:
            logger.error(f"切割图片时发生异常: {redact_text(e)[:240]}")
            split_files = []
            split_duration = None

        if not split_files:
            yield event.plain_result("❌ 图片切割失败，未生成有效切片。")
            return

        if split_duration is not None:
            yield event.plain_result(f"⏱️ 切割耗时 {split_duration:.1f}s")

        node_content = [Plain("切片：")]
        for file_path in split_files:
            try:
                node_content.append(AstrImage.fromFileSystem(file_path))
            except Exception:
                node_content.append(Plain(f"[切片发送失败]: {file_path}"))

        sender_id = "0"
        try:
            if hasattr(event, "message_obj") and getattr(event, "message_obj", None):
                sender_id = getattr(event.message_obj, "self_id", "0")
        except Exception:
            pass

        node = Node(uin=sender_id, name="Gemini切图", content=node_content)
        yield event.chain_result([node])

    @filter.command("生图帮助")
    async def show_help(self, event: AstrMessageEvent):
        """显示插件使用帮助"""
        group_id = self.rate_limiter.get_group_id_from_event(event)
        if group_id and self.cfg.group_limit_list:
            if (
                self.cfg.group_limit_mode == "blacklist"
                and group_id in self.cfg.group_limit_list
            ):
                return
            if (
                self.cfg.group_limit_mode == "whitelist"
                and group_id not in self.cfg.group_limit_list
            ):
                return

        smart_retry_status = "✓ 启用" if self.cfg.enable_smart_retry else "✗ 禁用"
        avatar_status = "✓ 启用" if self.cfg.auto_avatar_reference else "✗ 禁用"
        first_candidate = self._first_generation_candidate()
        first_settings = (
            getattr(first_candidate, "settings", None) or {} if first_candidate else {}
        )
        provider_summary = (
            ", ".join(
                f"{getattr(candidate, 'id', '?')}:{getattr(candidate, 'model', '') or '?'}"
                for candidate in (getattr(self.cfg, "provider_candidates", []) or [])
            )
            or "未配置"
        )
        grounding_enabled = any(
            bool((getattr(candidate, "settings", None) or {}).get("enable_grounding"))
            for candidate in (getattr(self.cfg, "provider_candidates", []) or [])
        )
        grounding_status = "✓ 启用" if grounding_enabled else "✗ 禁用"

        # 限流状态显示：优先显示规则数量，其次显示默认限流设置
        rate_limit_rules = self.cfg.rate_limit_rules
        default_rate_limit = self.cfg.default_rate_limit
        if rate_limit_rules:
            enabled_rules = [r for r in rate_limit_rules if r.get("enabled", True)]
            rate_limit_status = f"✓ {len(enabled_rules)} 条规则"
        elif default_rate_limit.get("enabled", False):
            period = default_rate_limit.get("period_seconds", 60)
            max_requests = default_rate_limit.get("max_requests", 5)
            rate_limit_status = f"✓ 默认 {max_requests}次/{period}秒"
        else:
            rate_limit_status = "✗ 禁用"

        template_data = {
            "title": f"Gemini 图像生成插件 {self.version}",
            "model": provider_summary,
            "api_type": getattr(first_candidate, "api_type", "")
            if first_candidate
            else "",
            "resolution": first_settings.get("resolution") or "1K",
            "aspect_ratio": first_settings.get("aspect_ratio") or "1:1",
            "api_keys_count": sum(
                len(getattr(candidate, "api_keys", []) or [])
                for candidate in (getattr(self.cfg, "provider_candidates", []) or [])
            ),
            "grounding_status": grounding_status,
            "avatar_status": avatar_status,
            "smart_retry_status": smart_retry_status,
            "total_timeout": self.cfg.total_timeout,
            "rate_limit_status": rate_limit_status,
            "enable_sticker_split": self.cfg.enable_sticker_split,
        }

        templates_dir = os.path.join(os.path.dirname(__file__), "templates")
        service_settings = self.raw_config.get("service_settings", {})
        theme_settings = service_settings.get("theme_settings", {})

        if self.cfg.help_render_mode == "text":
            yield event.plain_result(render_text(template_data))
            return

        if self.cfg.help_render_mode == "local":
            try:
                img_bytes = render_local_pillow(
                    templates_dir, theme_settings, template_data
                )
                from .tl.tl_utils import _build_image_path

                img_path = _build_image_path("png", "help")
                with open(img_path, "wb") as f:
                    f.write(img_bytes)
                yield event.image_result(str(img_path))
                logger.info("本地 Pillow 帮助图片生成成功")
                return
            except Exception as e:
                logger.error(f"本地 Pillow 渲染失败: {redact_text(str(e))[:240]}")
                yield event.plain_result(render_text(template_data))
                return

        try:
            template_path = get_template_path(templates_dir, theme_settings, ".html")
            with open(template_path, encoding="utf-8") as f:
                jinja2_template = f.read()

            render_opts = {}
            if self.cfg.html_render_options.get("quality") is not None:
                render_opts["quality"] = self.cfg.html_render_options["quality"]
            for key in (
                "type",
                "full_page",
                "omit_background",
                "scale",
                "animations",
                "caret",
                "timeout",
            ):
                if key in self.cfg.html_render_options:
                    render_opts[key] = self.cfg.html_render_options[key]

            try:
                html_image_url = await self.html_render(
                    jinja2_template, template_data, options=render_opts or None
                )
            except TypeError:
                html_image_url = await self.html_render(jinja2_template, template_data)
            logger.info(f"HTML帮助图片生成成功 (使用模板: {template_path.name})")
            yield event.image_result(html_image_url)

        except Exception as e:
            logger.error(f"HTML帮助图片生成失败: {redact_text(str(e))[:240]}")
            yield event.plain_result(render_text(template_data))

    @filter.command("改图")
    @provider_operation("command")
    async def modify_image(self, event: AstrMessageEvent, prompt: str):
        """根据提示词修改或重做图像"""
        async with aclosing(generation.modify_image(self, event, prompt)) as results:
            async for result in results:
                yield result

    @filter.command("换风格")
    @provider_operation("command")
    async def change_style(self, event: AstrMessageEvent, style: str, prompt: str = ""):
        """改变图像风格"""
        async with aclosing(
            generation.change_style(self, event, style, prompt)
        ) as results:
            async for result in results:
                yield result

    # 兼容属性: 大部分 PluginConfig 字段通过 __getattr__ 转发到 self.cfg
    # 旧版本曾为 30+ 字段定义显式 property,实际全工作区无调用方;此处折叠以减少样板。

    def __getattr__(self, name: str):
        """未在类上定义的属性回退到 self.cfg,保持向后兼容。

        注意: 仅当属性查找走完正常 MRO 仍找不到时才会调用,因此不会影响
        类内显式定义的属性(如下方 ``image_input_mode`` / ``config``)。
        """
        # 避免初始化阶段或 cfg 缺失时进入死循环
        cfg = self.__dict__.get("cfg")
        if cfg is not None and hasattr(cfg, name):
            return getattr(cfg, name)
        raise AttributeError(name)

    @property
    def image_input_mode(self) -> str:
        return "force_base64"

    @property
    def config(self) -> dict:
        return self.raw_config
