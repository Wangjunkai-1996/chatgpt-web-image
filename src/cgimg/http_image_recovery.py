"""Collect a late result from the managed submission's own turn."""
import base64
import time

from cgimg import http_diagnostics as diag
from cgimg.http_image_poll import _active_turn, _image_tool, is_policy_refusal, recovery_image_ids
from cgimg.http_image_trace import ImageResultError, is_image_quota_reply, needs_local_file
from cgimg.http_managed import may_have_submitted
from cgimg.http_poll_trace import checkpoint
from cgimg.http_sqlite_worker import SqliteTransportWork
from cgimg.http_turn_failure import check_empty_turn
from cgimg.http_upstream_errors import RECOVERY_READ_ERRORS, transport_code


def _awaiting_output(document, conversation_id, message_id):
    nodes = _active_turn(document, conversation_id, message_id)
    if not nodes:
        return False
    leaf = nodes[document["current_node"]]["message"]
    metadata = leaf.get("metadata")
    if leaf.get("end_turn") is True or isinstance(metadata, dict) and metadata.get("is_error"):
        return False
    role = leaf["author"].get("role")
    if leaf.get("status") in ("failed", "error", "cancelled"):
        return False
    return (role == "user" or role == "assistant" and leaf.get("end_turn") is False
            or role == "tool" and _image_tool(leaf) and leaf.get("status") in ("pending", "queued", "running", "in_progress"))


def recover_image_result(work, backend, last_output, *, timed_out_conversation=None,
                         after_stream_timeout=False, model=None):
    from services.config import config
    from services.openai_backend_api import ImageContentPolicyError
    from services.protocol.conversation import ImageOutput

    evidence = getattr(work, "upstream_evidence", {})
    conversation_id = getattr(work, "stream_conversation_id", None)
    message_id = getattr(work, "submitted_message_id", None)
    after_poll = timed_out_conversation is not None
    late_recovery = after_poll or after_stream_timeout
    if (not conversation_id or not message_id or evidence.get("moderation_blocked") or evidence.get("stream_error")):
        return None
    # A stream reference alone cannot rule out a finished output on the submitted turn.
    if not after_stream_timeout and (not evidence.get("saw_done") or evidence.get("saw_image_ref")):
        return None
    if late_recovery:
        if after_poll and conversation_id != timed_out_conversation:
            return None
        quota_notice = False
    else:
        if (last_output is None or last_output.kind != "message" or conversation_id != last_output.conversation_id
                or is_policy_refusal(last_output.text) or needs_local_file(evidence, last_output.text)):
            return None
        quota_notice = is_image_quota_reply(last_output.text)
    if not after_stream_timeout and not quota_notice and not evidence.get("tool_invoked"):
        return None

    now = time.monotonic()
    # All late reads and the download share the same short budget.
    deadline = min(work.deadline, now + (3 if late_recovery else config.image_poll_timeout_secs))
    if deadline <= now:
        return None
    submitted = work.snapshot(backend.access_token) if isinstance(work, SqliteTransportWork) else may_have_submitted(work)
    if not submitted:
        return None

    # Keep every GET, including the signed download, on the original worker's budget.
    work.image_recovery_deadline = deadline
    try:
        with diag.measure(work, "result_recovery"):
            reads = 0
            if after_stream_timeout:
                diag.poll_retry(work, "upstream_timeout", None, stage="stream")
            delay = 0 if quota_notice or late_recovery else config.image_poll_initial_wait_secs
            # Leave the worker time to settle when another poll can no longer start.
            while time.monotonic() + delay < deadline:
                time.sleep(delay)
                if time.monotonic() >= deadline:
                    break
                if not late_recovery:
                    work.result_poll = (f"https://chatgpt.com/backend-api/conversation/{conversation_id}", deadline)
                try:
                    diag.enter(work, "poll")
                    checkpoint(work, recovery="reading")
                    reads += 1
                    document = backend._get_conversation(conversation_id)
                finally:
                    work.result_poll = None
                try:
                    files, sediments = recovery_image_ids(
                        backend, document, conversation_id, message_id, output_format=getattr(work, "image_format", "png"),
                        require_finished_tool=after_stream_timeout,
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
                        return ImageOutput(kind="result", model=model if late_recovery else last_output.model,
                                           index=1 if late_recovery else last_output.index,
                                           total=1 if late_recovery else last_output.total,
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
                    if (after_stream_timeout and reads < 3 and not evidence.get("saw_image_ref")
                            and _awaiting_output(document, conversation_id, message_id)):
                        delay = 0.75
                        continue
                if late_recovery or not evidence.get("tool_invoked"):
                    break
                delay = config.image_poll_interval_secs
    except Exception as exc:
        code = transport_code(exc)
        if not after_stream_timeout or code not in RECOVERY_READ_ERRORS:
            raise
        checkpoint(work, recovery="read_error", read_error=code)
    finally:
        work.image_recovery_deadline = None
    return None
