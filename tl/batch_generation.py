"""为原生后台批量任务整理子项结果。"""

from __future__ import annotations

from typing import Any

from .core.models import Job
from .core.results import GenerationResult
from .core.states import JobState
from .llm_output import image_locations, sanitize_text
from .v2_bridge import split_artifacts


def batch_item_name(job: Job) -> str:
    return str(job.request.metadata.get("item_name") or job.job_id)


def batch_item_result(job: Job, result: GenerationResult | None) -> dict[str, Any]:
    artifacts = result.artifacts if result else ()
    paths, urls = image_locations(*split_artifacts(artifacts))
    target = job.request.image_count
    error = (
        job.error_message
        or job.error_code
        or (result.stats.get("fill_error") if result else None)
    )
    if not error and job.state is JobState.CANCELLED:
        error = "批量项已取消"
    return {
        "name": batch_item_name(job),
        "requested_images": target,
        "generated_images": len(artifacts),
        "success": len(artifacts) >= target,
        "error": sanitize_text(error),
        "image_urls": urls,
        "image_paths": paths,
        "provider": result.provider if result else None,
        "model": result.model if result else None,
        "alias": result.stats.get("successful_model_alias") if result else None,
        "candidate_id": result.candidate_id if result else None,
    }
