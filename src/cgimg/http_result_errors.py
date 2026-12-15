"""Public image result errors shared by HTTP responses and redacted diagnostics."""
from typing import NamedTuple


class ResultErrorSpec(NamedTuple):
    status: int
    code: str
    message: str
    param: str | None = None


GENERATION_FAILED = ResultErrorSpec(
    502, "image_generation_failed",
    "Image generation failed before an image was returned. The upstream result is unknown.",
)

RESULT_ERRORS = {
    "content_policy_violation": ResultErrorSpec(
        400, "content_policy_violation",
        "The image request was blocked by upstream content policy.",
    ),
    "local_file_required": ResultErrorSpec(
        422, "image_local_file_required",
        "The upstream needs a local file or project to fulfill the prompt. "
        "Describe the image directly, upload a reference image through the image edits endpoint, "
        "or run the local project and save its output on your device.",
        param="prompt",
    ),
    "text_only_response": ResultErrorSpec(
        502, "image_text_only",
        "The upstream replied with text and returned no image. "
        "Describe the desired image directly and include any required visual references.",
    ),
    "image_result_missing": ResultErrorSpec(
        502, "image_result_missing",
        "The upstream signaled an image result or tool activity, but no image was available to return.",
    ),
    "image_upstream_turn_error": ResultErrorSpec(
        502, "image_upstream_turn_error",
        "The upstream ended the image request with an error and returned no image.",
    ),
    "result_poll_timeout": ResultErrorSpec(
        502, "image_request_timeout",
        "The upstream did not return an image before result polling timed out. "
        "The generation outcome is unknown.",
    ),
    "upstream_quota_exhausted": ResultErrorSpec(
        502, "image_upstream_quota_exhausted",
        "The upstream account reported insufficient image generation quota. No image was returned.",
    ),
}
