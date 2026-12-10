"""原生后台单图的历史引用与任务记录。"""

from __future__ import annotations

from typing import Any

from .core.results import GenerationResult
from .llm_output import image_locations
from .v2_bridge import split_artifacts


def generation_reference_note(plugin: Any, job_id: Any) -> str:
    """成功结果附上的生成记录引用。历史关闭或记录里没有可引用的图时返回空字符串。"""

    tracker = getattr(plugin, "generation_tracker", None)
    if not job_id or tracker is None or not getattr(tracker, "enabled", False):
        return ""
    record = tracker.get(str(job_id)) or {}
    # 归档不完整的记录里没有画廊图，gen: 无法解析，不能让模型去引用。
    image_count = len(record.get("images") or [])
    if not image_count:
        return ""
    lines = [f"本次生成记录：gen:{job_id}"]
    if image_count > 1:
        lines.append(
            f"共 {image_count} 张，可用 gen:{job_id}#<序号> 选第几张，序号从 1 开始。"
        )
    cross_session = getattr(
        getattr(plugin, "cfg", None), "reference_cross_session", False
    )
    if not record.get("shared") and not cross_session:
        lines.append(
            "用户表示要在别的群或私聊里使用这张图时，先征得同意再调用 gemini_image_share。"
        )
    return "\n".join(lines)


def single_task_record_changes(
    result: GenerationResult | None, *, message: str, delivered: bool
) -> dict[str, Any]:
    """将单图生成结果投影为可查询的后台任务记录。"""
    success = result is not None
    item = {
        "name": "single",
        "success": success,
        "provider": result.provider if result else None,
        "model": result.model if result else None,
        "alias": result.stats.get("successful_model_alias") if result else None,
        "candidate_id": result.candidate_id if result else None,
        "delivery_success": delivered,
    }
    if result is not None:
        urls, paths = split_artifacts(result.artifacts)
        item["image_paths"], item["image_urls"] = image_locations(urls, paths)
    return {
        "status": "succeeded" if success else "failed",
        "message": message,
        "completed_items": 1,
        "succeeded_items": int(success),
        "failed_items": int(not success),
        "items": [item],
    }
