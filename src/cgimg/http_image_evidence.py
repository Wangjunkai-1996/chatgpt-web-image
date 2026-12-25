"""Closed vocabulary for private image diagnostics and the submission trace UUID."""
from cgimg.http_image_trace import RESULT_ERROR_CODES, request_id
from cgimg.http_managed_schema import OBSERVATION_CODES, OBSERVATION_STAGES
from cgimg.http_turn_evidence import (
    BRANCH_ERROR_FIELDS, POLL_STATUSES, TURN_DETAIL_COUNTS, TURN_DETAIL_STATUS, TURN_VALUES, valid_notice_fingerprint,
)

LOCAL_CODES = {"worker_timeout", "worker_failed", "lease_revoked", "invalid_image",
               "no_image", "worker_interrupted", "upscale_failed"}
CODES = LOCAL_CODES | OBSERVATION_CODES | {
    "upstream_connection_error", "upstream_stream_error", "upstream_response_invalid",
    "upstream_transport_error", "upstream_http_error", "local_processing_error",
    "worker_start_failed", "worker_protocol_error", "settlement_failed", *RESULT_ERROR_CODES.values(),
}
STAGES = OBSERVATION_STAGES | {"unknown", "prepare", "upload", "stream", "process"}
TIMING_PHASES = {"formatter", "validate", "upscale_wait", "upscale", "encode", "worker_io", "result_recovery"}
PUBLIC_IMAGE_ERRORS = {"http_error", "invalid_request", "image_upload_too_large",
                       "upload_storage_unavailable", "upstream_not_configured", "server_busy", "service_maintenance",
                       "account_store_unavailable", "image_auth_unavailable", "image_generation_failed", "upscale_failed",
                       *RESULT_ERROR_CODES.values()}

_STREAM = ("saw_event", "saw_done", "saw_conversation", "saw_image_ref", "moderation_blocked",
           "tool_invoked", "image_turn", "stream_error", "source_validated", "source_correlated")
_STREAM_STATES = ("reading", "done", "eof", "hard_timeout", "read_error", "stopped")
_STREAM_NUMBERS = ("stream_events", "first_event_ms", "last_event_ms", "first_ref_ms",
                   "stream_elapsed_ms", "stream_limit_ms", "close_start_ms", "close_end_ms")
_FLAGS = ("task_error_seen", "task_image_seen", "turn_error_seen", "turn_image_seen", "turn_pending",
          "end_turn", "hidden", "is_error", "policy_match", "refusal_seen", "tool_failure",
          "timeout_with_task_error", "branch_error_image_tool", "branch_error_hidden")
_COUNTS = ("reads", "read_errors", "matched_reads", "task_reads", "task_read_errors",
           "candidates", "accepted", "elapsed_ms", "dropped_changes", *TURN_DETAIL_COUNTS)
_VALUES = {
    **TURN_VALUES,
    "turn_check": ("nonterminal", "not_visible", "tool_input", "image_seen", "pending_work",
                   "stream_unverified", "confirming", "confirmed"),
    "turn": ("matched", "unmatched", "missing_ids", "missing_graph", "wrong_conversation"),
    "role": ("user", "assistant", "tool", "other"),
    "branch_error_role": ("assistant", "tool"),
    "branch_error_status": POLL_STATUSES,
    "branch_error_code": TURN_VALUES["turn_code"],
    "branch_error_type": TURN_VALUES["turn_type"],
    "image_tool_status": POLL_STATUSES,
    "channel": ("commentary", "final", "other"),
    "status": POLL_STATUSES,
    "task": (*POLL_STATUSES, "empty", "multiple", "read_error", "unmatched"),
    "recovery": ("reading", "no_output", "read_error", "resolving", "downloading", "no_url",
                 "no_bytes", "late", "recovered"),
}
CHANGE_LIMIT = 8
_CHANGE_KEYS = {
    "task": ("task", "task_error_seen", "task_image_seen"),
    "turn": ("turn", "role", "channel", "status", "is_error", "hidden", "end_turn", "candidates",
             "turn_error_seen", "turn_image_seen", "policy_match", *TURN_VALUES, "notice_fingerprint",
             "branch_error_role", "branch_error_status", "branch_error_code", "branch_error_type",
             *TURN_DETAIL_STATUS, "image_tool_calls", "image_tool_replies", "turn_output_refs"),
    "recovery": ("recovery", "accepted"),
    "poll": ("accepted", "policy_match", "refusal_seen", "tool_failure", "timeout_with_task_error", "turn_check"),
}
_READ_ERRORS = {"upstream_timeout", "upstream_connection_error", "upstream_http_error",
                "upstream_response_invalid", "upstream_stream_error", "upstream_transport_error", "unknown"}


def safe_stream(value):
    if not isinstance(value, dict):
        return {}
    result = {key: value[key] for key in _STREAM if type(value.get(key)) is bool}
    if trace_id := request_id(value.get("submit_trace_id")):
        result["submit_trace_id"] = trace_id
    if value.get("stream_state") in _STREAM_STATES:
        result["stream_state"] = value["stream_state"]
    for field in ("code", "type"):
        key = "stream_error_" + field
        if isinstance(item := value.get(key), str) and item in TURN_VALUES["turn_" + field]:
            result[key] = item
    for key in _STREAM_NUMBERS:
        if type(number := value.get(key)) is int and 0 <= number < 86_400_000:
            result[key] = number
    return result


def _poll_fields(value):
    if not isinstance(value, dict):
        return {}
    result = {key: value[key] for key in _FLAGS if type(value.get(key)) is bool}
    if valid_notice_fingerprint(value.get("notice_fingerprint")):
        result["notice_fingerprint"] = value["notice_fingerprint"]
    for key in _COUNTS:
        if type(count := value.get(key)) is int and count >= 0:
            result[key] = min(count, 99_999_999)
    for key, allowed in _VALUES.items():
        if isinstance(item := value.get(key), str) and item in allowed:
            result[key] = item
    return result


def safe_change(source, fields):
    if not isinstance(source, str) or source not in _CHANGE_KEYS:
        return {}
    summary = _poll_fields(fields)
    result = {k: summary[k] for k in _CHANGE_KEYS[source] if k in summary}
    error, status = fields.get("read_error"), fields.get("http_status")
    if source in ("task", "turn", "recovery") and isinstance(error, str) and error in _READ_ERRORS:
        result["read_error"] = error
        if type(status) is int and 100 <= status <= 599:
            result["http_status"] = status
    return {"source": source, **result} if result else {}


def safe_poll(value):
    result = _poll_fields(value)
    if not isinstance(value, dict) or not isinstance(changes := value.get("changes"), list):
        return result
    for row in changes[:CHANGE_LIMIT]:
        if not isinstance(row, dict) or not (change := safe_change(row.get("source"), row)):
            continue
        at, last, count = row.get("at_ms"), row.get("last_ms"), row.get("count")
        if (type(at) is int and type(last) is int and 0 <= at <= last <= 99_999_999
                and type(count) is int and 1 <= count <= 99_999_999):
            change.update(at_ms=at, last_ms=last, count=count)
            result.setdefault("changes", []).append(change)
    return result


def attribution(entry):
    """Use the first recorded fault. Task-list observations alone cannot prove a turn outcome."""
    code = entry["code"]
    poll = safe_poll(entry.get("poll"))
    stream = safe_stream(entry.get("upstream"))
    if code not in {"worker_failed", "no_image", "upstream_timeout", *RESULT_ERROR_CODES.values()}:
        return code
    if stream.get("moderation_blocked") or poll.get("policy_match"):
        return "content_policy_violation"
    if poll.get("tool_failure"):
        return "image_tool_failed"
    if poll.get("refusal_seen"):
        return "upstream_refusal"
    if poll.get("timeout_with_task_error"):
        return "poll_timeout_with_task_error"
    if poll.get("recovery") in ("no_url", "no_bytes", "late") and entry["stage"] == "download":
        return "recovery_" + poll["recovery"]
    if entry.get("terminal_reason") != "result_poll_timeout":
        if code in {"worker_failed", "no_image"}:
            if stream.get("stream_error"):
                return "stream_error"
            if stream.get("saw_done") is False:
                return "incomplete_stream" if stream.get("saw_event") else "empty_stream"
        return code
    if not poll:
        return "poll_evidence_missing"
    if not poll.get("reads"):
        return "poll_read_failed" if poll.get("read_errors") else "poll_no_reads"
    if not poll.get("matched_reads"):
        return "poll_turn_unverified"
    if poll.get("turn_error_seen"):
        return "poll_unclassified_turn_error"
    if poll.get("turn_image_seen") and not poll.get("accepted"):
        return "poll_unaccepted_image_reference"
    if poll.get("status") == "in_progress":
        return "poll_last_seen_in_progress"
    return "poll_no_terminal_result"
