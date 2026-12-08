"""Collect a late result from the managed submission that just finished streaming."""
import base64
import time

from cgimg import http_diagnostics as diag
from cgimg.http_image_poll import image_quota_denied, is_policy_refusal, recovery_image_ids
from cgimg.http_image_trace import ImageResultError, is_image_quota_reply, needs_local_file
from cgimg.http_managed import may_have_submitted


def recover_image_result(work, backend, last_output):
    from services.config import config
    from services.protocol.conversation import ImageOutput

    evidence = getattr(work, "upstream_evidence", {})
    conversation_id = getattr(work, "stream_conversation_id", None)
    message_id = getattr(work, "submitted_message_id", None)
    if (last_output is None or last_output.kind != "message" or not conversation_id or not message_id
            or conversation_id != last_output.conversation_id or not evidence.get("saw_done")
            or evidence.get("saw_image_ref")
            or evidence.get("moderation_blocked") or evidence.get("stream_error")
            or is_policy_refusal(last_output.text) or needs_local_file(evidence, last_output.text)):
        return None
    quota_notice = is_image_quota_reply(last_output.text)
    if not quota_notice and not evidence.get("tool_invoked"):
        return None

    now = time.monotonic()
    deadline = min(work.deadline, now + config.image_poll_timeout_secs)
    if deadline <= now or not may_have_submitted(work):
        return None

    # Keep every GET, including the signed download, on the original worker's budget.
    work.image_recovery_deadline = deadline
    try:
        with diag.measure(work, "result_recovery"):
            delay = 0 if quota_notice else config.image_poll_initial_wait_secs
            # Leave the worker time to settle when another poll can no longer start.
            while time.monotonic() + delay < deadline:
                time.sleep(delay)
                if time.monotonic() >= deadline:
                    break
                work.result_poll = (f"https://chatgpt.com/backend-api/conversation/{conversation_id}", deadline)
                try:
                    document = backend._get_conversation(conversation_id)
                finally:
                    work.result_poll = None
                files, sediments = recovery_image_ids(backend, document, conversation_id, message_id)
                if files or sediments:
                    urls = backend.resolve_conversation_image_urls(conversation_id, files, sediments, poll=False)
                    images = backend.download_image_bytes(urls[:1]) if urls else []
                    if images and images[0] and time.monotonic() < deadline:
                        return ImageOutput(kind="result", model=last_output.model, index=last_output.index,
                                           total=last_output.total, conversation_id=conversation_id,
                                           data=[{"b64_json": base64.b64encode(images[0]).decode("ascii")}])
                elif image_quota_denied(document, conversation_id, message_id):
                    raise ImageResultError("upstream_quota_exhausted")
                if not evidence.get("tool_invoked"):
                    break
                delay = config.image_poll_interval_secs
    finally:
        work.image_recovery_deadline = None
    return None
