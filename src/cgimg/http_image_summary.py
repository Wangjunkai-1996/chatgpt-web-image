"""Public v2 batch summaries derived from the result of one dispatch."""
from typing import Literal, TypedDict


class ImageSummary(TypedDict):
    outcome: Literal["complete", "partial", "failed"]
    requested_images: int | None
    response_images: int
    reason: str | None


_PARTIAL_REASONS = {
    "worker_limit": "capacity",
    "pool_lock_busy": "capacity",
    "no_eligible_accounts": "capacity",
    "no_accounts_configured": "capacity",
    "replacement_shortfall": "capacity",
    "reselection_exhausted": "capacity",
    "upstream_quota_exhausted": "capacity",
    "request_deadline": "request_deadline",
    "result_poll_timeout": "result_timeout",
    "submit_failed": "processing_failed",
    "account_store_unavailable": "processing_failed",
    "upscale_failed": "processing_failed",
    "content_policy_violation": "processing_failed",
    "local_file_required": "processing_failed",
    "text_only_response": "processing_failed",
    "image_result_missing": "processing_failed",
    "image_upstream_turn_error": "processing_failed",
    "mixed_worker_errors": "mixed",
}


def completed_summary(requested: int, delivered: int, stop_reason: str | None) -> ImageSummary:
    if delivered == requested:
        return {"outcome": "complete", "requested_images": requested, "response_images": delivered, "reason": None}
    reason = _PARTIAL_REASONS.get(stop_reason, "unknown") if stop_reason else "unknown"
    return {"outcome": "partial", "requested_images": requested, "response_images": delivered, "reason": reason}


def failed_summary(requested: int | None, error_code: str) -> ImageSummary:
    return {"outcome": "failed", "requested_images": requested, "response_images": 0, "reason": error_code}
