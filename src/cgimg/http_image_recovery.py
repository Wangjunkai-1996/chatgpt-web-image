"""Collect a late result from the managed submission that just finished streaming."""
import base64
import time

from cgimg import http_diagnostics as diag
from cgimg.http_image_poll import is_policy_refusal, recovery_image_ids
from cgimg.http_image_trace import ImageResultError, is_image_quota_reply, needs_local_file
from cgimg.http_managed import may_have_submitted
from cgimg.http_poll_trace import checkpoint
from cgimg.http_sqlite_worker import SqliteTransportWork
from cgimg.http_turn_failure import check_empty_turn


def recover_image_result(work, backend, last_output, *, timed_out_conversation=None, model=None):
    from services.config import config
    from services.openai_backend_api import ImageContentPolicyError
    from services.protocol.conversation import ImageOutput

    evidence = getattr(work, "upstream_evidence", {})
    conversation_id = getattr(work, "stream_conversation_id", None)
    message_id = getattr(work, "submitted_message_id", None)
    after_poll = timed_out_conversation is not None
    if (not conversation_id or not message_id or not evidence.get("saw_done") or evidence.get("saw_image_ref")
            or evidence.get("moderation_blocked") or evidence.get("stream_error")):
        return None
    if after_poll:
        if conversation_id != timed_out_conversation:
            return None
        quota_notice = False
    else:
        if (last_output is None or last_output.kind != "message" or conversation_id != last_output.conversation_id
                or is_policy_refusal(last_output.text) or needs_local_file(evidence, last_output.text)):
            return None
        quota_notice = is_image_quota_reply(last_output.text)
    if not quota_notice and not evidence.get("tool_invoked"):
        return None

    now = time.monotonic()
    # One last read can recover late output without adding another polling window.
    deadline = min(work.deadline, now + (3 if after_poll else config.image_poll_timeout_secs))
    if deadline <= now:
        return None
    submitted = work.snapshot(backend.access_token) if isinstance(work, SqliteTransportWork) else may_have_submitted(work)
    if not submitted:
        return None

    # Keep every GET, including the signed download, on the original worker's budget.
    work.image_recovery_deadline = deadline
    try:
        with diag.measure(work, "result_recovery"):
            delay = 0 if quota_notice or after_poll else config.image_poll_initial_wait_secs
            # Leave the worker time to settle when another poll can no longer start.
            while time.monotonic() + delay < deadline:
                time.sleep(delay)
                if time.monotonic() >= deadline:
                    break
                if not after_poll:
                    work.result_poll = (f"https://chatgpt.com/backend-api/conversation/{conversation_id}", deadline)
                try:
                    diag.enter(work, "poll")
                    checkpoint(work, recovery="reading")
                    document = backend._get_conversation(conversation_id)
                finally:
                    work.result_poll = None
                try:
                    files, sediments = recovery_image_ids(
                        backend, document, conversation_id, message_id, output_format=getattr(work, "image_format", "png"),
                    )
                except ImageContentPolicyError:
                    checkpoint(work, refusal_seen=True)
                    raise
                except ImageResultError as exc:
                    if exc.reason == "content_policy_violation":
                        checkpoint(work, policy_match=True)
                    if exc.reason == "image_result_missing":
                        checkpoint(work, tool_failure=True)
                    raise
                checkpoint(work, accepted=len(files) + len(sediments),
                           recovery="resolving" if files or sediments else "no_output")
                if files or sediments:
                    work.pending_turn_error = None
                    diag.enter(work, "download")
                    urls = backend.resolve_conversation_image_urls(conversation_id, files, sediments, poll=False)
                    checkpoint(work, recovery="downloading" if urls else "no_url")
                    images = backend.download_image_bytes(urls[:1]) if urls else []
                    if images and images[0] and time.monotonic() < deadline:
                        checkpoint(work, recovery="recovered")
                        return ImageOutput(kind="result", model=model if after_poll else last_output.model,
                                           index=1 if after_poll else last_output.index,
                                           total=1 if after_poll else last_output.total,
                                           conversation_id=conversation_id,
                                           data=[{"b64_json": base64.b64encode(images[0]).decode("ascii")}])
                    if urls:
                        checkpoint(work, recovery="late" if images and images[0] else "no_bytes")
                    if after_poll:
                        error = ImageResultError("image_result_missing")
                        diag.capture(work, error, stage="download", code="no_image", terminal_reason=error.reason)
                        raise error
                else:
                    check_empty_turn(work, document, conversation_id)
                if after_poll or not evidence.get("tool_invoked"):
                    break
                delay = config.image_poll_interval_secs
    finally:
        work.image_recovery_deadline = None
    return None
