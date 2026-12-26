"""Retain bounded request timing records independently of the container log."""
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import re

from cgimg.http_capacity_evidence import safe_capacity
from cgimg.http_error_archive import current_case, error_log
from cgimg.http_image_evidence import (CODES, PUBLIC_IMAGE_ERRORS, STAGES, TIMING_PHASES, safe_poll, safe_stream)
from cgimg.http_image_models import IMPLEMENTED_WEB_MODELS
from cgimg.http_image_trace import RESULT_ERROR_CODES, request_id

_log = logging.getLogger(__name__)
_file_log = logging.getLogger("cgimg.image_events")
_file_log.propagate = False
_file_log.setLevel(logging.INFO)
_MAX_BYTES = 10 * 1024 * 1024
EVENT_BACKUPS = 3
ERROR_BACKUPS = 9
_ATTEMPTS = ("initial_attempts", "initial_conflicts", "retry_attempts", "retry_successes",
             "retry_unavailable", "pool_lock_wait_ms")
_FIELDS = {
    "image_request_admission": (
        "cohort", "requested_images", "batch_concurrency", "max_wave_size",
        "initial_wait_ms", "continuation_wait_ms", "pool_lock_wait_ms", "stop_reason",
        "pool_lock_first_busy_at", "pool_lock_last_busy_at",
    ),
    "image_admission_rejected": ("reason",),
    "image_admission_reselection": _ATTEMPTS,
    "image_admission_attempts": _ATTEMPTS,
    "image_edit_upload_timing": ("outcome", "reference_count", "bytes_read", "duration_ms", "wait_ms", "reference_failure"),
    "image_poll_retry": ("stage", "code", "http_status"),
    "image_request_result": (
        "route", "requested_images", "response_images", "outcome", "http_status",
        "error_code", "transport", "duration_ms", "request_stage", "error_param",
    ),
    "image_worker_timing": ("route", "outcome", "upscale", "child_timing_missing", "timing_ms"),
    "image_worker_failure": ("stage", "code", "http_status", "terminal_reason", "attribution", "exit_code"),
    "image_worker_settlement_failed": ("pending",),
    "image_worker_settlement_recovered": ("settlement",),
    "image_attempt_recovery_hold": ("hold_reason",),
}
_TIMINGS = TIMING_PHASES | {"worker"} | {"stage_" + stage for stage in STAGES}
_EXCEPTIONS = {
    "ImageResultError", "ImageContentPolicyError", "ImagePollTimeoutError", "ImageStreamHardTimeoutError",
    "InvalidImageOutput", "SuperResolutionError", "UpstreamHTTPError", "UpstreamIssue", "LeaseBusy",
    "TimeoutError", "Timeout", "ConnectTimeout", "ReadTimeout", "ConnectionError", "ConnectionResetError",
    "RequestException", "ProxyError", "HTTPError", "IncompleteRead", "ChunkedEncodingError", "OSError",
    "FileNotFoundError", "PermissionError", "MemoryError", "LookupError", "RuntimeError", "KeyError",
    "ValueError", "TypeError", "AttributeError", "JSONDecodeError", "UnicodeError", "ValidationError",
    "LedgerBusy", "LedgerUnavailable", "WriteDenied", "RequestDeadlineExceeded",
    "DatabaseError", "IntegrityError", "OperationalError",
}
_ENUMS = {
    "cohort": {"ineligible", "batch_two", "control"},
    "route": {"edit", "generate"},
    "transport": {"json", "sse"},
    "upscale": {"disabled", "explicit", "auto"},
    "outcome": CODES | {"complete", "partial", "failed", "success", "validated", "settlement_failed",
                        "quota_zero", "quota_stale"},
    "stage": STAGES,
    "code": CODES,
    "request_stage": {"edit_upload", "dispatch", "response", "validate"},
    "error_code": PUBLIC_IMAGE_ERRORS,
    "reference_failure": {"empty_file", "unsupported_format", "mime_mismatch", "image_pixel_limit",
                          "total_pixel_limit", "animated_image", "decode_failed"},
    "error_param": {"size", "prompt", "n", "model", "quality", "output_format", "response_format", "user",
                    "frame_count", "frame_duration_ms", "upscale", "stream", "image", "image[]", "mask",
                    "partial_images", "reference_images", "background", "input_fidelity", "style", "markup",
                    "moderation", "output_compression"},
    "reason": {"edit_upload_busy", "worker_limit", "no_eligible_accounts", "eligibility_changed", "pool_lock_busy", "unknown"},
    "settlement": {"used", "rejected", "not_sent"},
    "hold_reason": {"refresh_outcome_unknown", "submission_outcome_unknown", "evidence_conflict",
                    "settlement_not_confirmed"},
    "stop_reason": {"worker_limit", "pool_lock_busy", "no_eligible_accounts", "request_deadline", "no_accounts_configured",
                    "client_disconnected",
                    "account_store_unavailable", "reservation_failed", "submit_failed", "worker_failed",
                    "mixed_worker_errors", "upscale_failed",
                    "reselection_exhausted", "replacement_shortfall", *RESULT_ERROR_CODES},
    "terminal_reason": {"moderation_blocked", "missing_image_data", "empty_stream", "incomplete_stream",
                        "completed_without_image", "no_image", *RESULT_ERROR_CODES},
    "attribution": CODES | {"image_tool_failed", "upstream_refusal", "poll_timeout_with_task_error",
                            "recovery_no_url", "recovery_no_bytes", "recovery_late", "stream_error",
                            "empty_stream", "incomplete_stream", "poll_evidence_missing", "poll_read_failed",
                            "poll_no_reads", "poll_turn_unverified", "poll_unclassified_turn_error",
                            "poll_unaccepted_image_reference", "poll_last_seen_in_progress", "poll_no_terminal_result"},
}


@contextmanager
def image_event_log(directory: str | None):
    if not directory:
        yield
        return
    path = Path(directory)
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.stat().st_mode & 0o077:
            raise PermissionError("Image event directory must be private")
        handler = RotatingFileHandler(path / "events.jsonl", maxBytes=_MAX_BYTES, backupCount=EVENT_BACKUPS,
                                      encoding="utf-8")
    except OSError as exc:
        _log.warning("image_event_log_unavailable (%s)", type(exc).__name__)
        yield
        return
    errors = RotatingFileHandler(path / "errors.jsonl", maxBytes=_MAX_BYTES, backupCount=ERROR_BACKUPS,
                                 encoding="utf-8", delay=True)
    _file_log.addHandler(handler)
    error_log.addHandler(errors)
    try:
        yield path
    finally:
        error_log.removeHandler(errors)
        errors.close()
        _file_log.removeHandler(handler)
        handler.close()


def _failure_source(entry, record):
    for key in ("exception", "cause"):
        if isinstance(name := entry.get(key), str):
            record[key] = name if name in _EXCEPTIONS else "unknown"
    if not isinstance(frames := entry.get("frames"), list):
        return
    for frame in frames[-5:]:
        if not isinstance(frame, list) or len(frame) != 3:
            continue
        filename, function, line = frame
        if (isinstance(filename, str) and re.fullmatch(r"(?:http_[a-z0-9_]{1,70}|openai_backend_api|conversation)\.py", filename)
                and isinstance(function, str) and re.fullmatch("[a-zA-Z_][a-zA-Z_0-9]{0,95}", function)
                and type(line) is int and 0 < line < 1_000_000):
            record.setdefault("frames", []).append(frame)


def safe_record(entry):
    """Apply the same allowlist on collection and offline review, including nested fields."""
    if not isinstance(entry, dict):
        return
    event = entry.get("event")
    fields = _FIELDS.get(event) if isinstance(event, str) else None
    if fields is None:
        return
    record = {"event": event}
    if isinstance(at := entry.get("at"), str) and re.fullmatch(r"[0-9T.:+Z-]{20,35}", at):
        record["at"] = at
    if isinstance(case_id := entry.get("case_id"), str) and re.fullmatch("[a-f0-9]{32}", case_id):
        record["case_id"] = case_id
    if isinstance(attempt := entry.get("attempt_id"), str) and re.fullmatch("[a-f0-9]{32}", attempt):
        record["attempt_id"] = attempt
    for key in ("pre_submission_rejected", "rejected_at_submission"):
        if entry.get(key) is True:
            record[key] = True
    for key in ("observed_at", "pool_lock_first_busy_at", "pool_lock_last_busy_at"):
        if (key == "observed_at" or key in fields) and isinstance(stamp := entry.get(key), str) and re.fullmatch(
                r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}\+00:00", stamp, re.ASCII):
            with suppress(ValueError):
                record[key] = datetime.fromisoformat(stamp).isoformat(timespec="milliseconds")
    if entry.get("model") in IMPLEMENTED_WEB_MODELS:
        record["model"] = entry["model"]
    if correlation := request_id(entry.get("sub2api_request_id")):
        record["sub2api_request_id"] = correlation
    for field in fields:
        if field not in entry or field in ("pool_lock_first_busy_at", "pool_lock_last_busy_at"):
            continue
        value = entry[field]
        if field == "timing_ms" and isinstance(value, dict):
            record[field] = {k: v for k, v in value.items() if k in _TIMINGS and type(v) in (int, float)
                             and 0 <= v < 86_400_000}
        elif field in _ENUMS:
            if (isinstance(value, str) and value in _ENUMS[field]) or (value is None and field == "error_code"):
                record[field] = value
        elif value is None or type(value) in (int, float, bool) and -1_000_000 <= value <= 1_000_000_000:
            record[field] = value
    if event == "image_poll_retry" and record.get("stage") == "stream":
        if poll := safe_poll(entry.get("poll")):
            record["poll"] = {k: poll[k] for k in ("reads", "read_errors", "recovery", "changes") if k in poll}
    if event == "image_worker_failure":
        _failure_source(entry, record)
        if isinstance(identifier := entry.get("id"), str) and re.fullmatch("[a-f0-9]{32}", identifier):
            record["id"] = identifier
        if isinstance(revision := entry.get("revision"), str) and re.fullmatch("[a-f0-9]{7,64}", revision):
            record["revision"] = revision
        if upstream := safe_stream(entry.get("upstream")):
            record["upstream"] = upstream
        if poll := safe_poll(entry.get("poll")):
            record["poll"] = poll
    if event in ("image_request_admission", "image_admission_rejected"):
        record.update(safe_capacity(entry))
    if event == "image_admission_reselection" and isinstance(rejected := entry.get("rejected"), dict):
        reasons = ("auth_invalid", "quota_exhausted", "quota_zero", "quota_stale", "lease_conflict")
        record["rejected"] = {key: rejected[key] for key in reasons
                              if type(rejected.get(key)) is int and 0 < rejected[key] <= 1_000_000}
    return record


def retain_image_event(entry):
    if not _file_log.handlers or not (record := safe_record(entry)):
        return
    record["at"] = datetime.now(UTC).isoformat(timespec="milliseconds")
    case = current_case.get()
    if case is not None:
        record["case_id"] = case.id
        if case.model in IMPLEMENTED_WEB_MODELS:
            record["model"] = case.model
    with suppress(TypeError, ValueError):
        line = json.dumps(record, separators=(",", ":"))
        _file_log.info("%s", line)
        if case is not None:
            case.collect(record, line)
