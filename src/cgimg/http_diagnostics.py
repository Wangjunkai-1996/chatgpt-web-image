"""Private, bounded failure evidence shared by one managed worker and its parent."""
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
import json
import logging
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import traceback
from itertools import islice
from uuid import uuid4

from cgimg import __version__
from cgimg.http_account_lock_timing import DIAGNOSTIC_FD_ENV as _FD_ENV, log_worker_lock_timings
from cgimg.http_event_log import retain_image_event
from cgimg.http_image_evidence import (CODES, LOCAL_CODES, PUBLIC_IMAGE_ERRORS, STAGES, TIMING_PHASES,
                                      attribution, safe_poll, safe_stream)
from cgimg.http_image_trace import ImageResultError, REQUEST_ID_ENV, RESULT_ERROR_CODES, request_id

_STAGE_BYTES = 16
_MAX_FAULT = 12288
_RETRY_OFFSET = _STAGE_BYTES + 2 * _MAX_FAULT
_TIMING_OFFSET = _RETRY_OFFSET + 512
_TIMING_BYTES = 2048
_POLL_OFFSET = _TIMING_OFFSET + _TIMING_BYTES
_POLL_BYTES = 8192
_STREAM_OFFSET = _POLL_OFFSET + _POLL_BYTES
_STREAM_BYTES = 1024
_log = logging.getLogger(__name__)
_timing_log = logging.getLogger("uvicorn.error")


def _observed_at():
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _retain_attempt(work, entry):
    if isinstance(entry, dict):
        row = {**entry, "attempt_id": getattr(work, "attempt_id", None)}
        lease = getattr(work, "image_lease", None)
        outcome = getattr(work, "image_outcome", None)
        if lease == "quota_rejected":
            # A confirmed quota 429 is an explicit rejection of a submitted request.
            row["rejected_at_submission"] = True
        elif lease == "auth_rejected" or (lease == "released" and outcome in ("quota_zero", "quota_stale")):
            row["pre_submission_rejected"] = True
        retain_image_event(row)


def _retain_parent_failure(work):
    if entry := getattr(work, "image_failure_event", None):
        _retain_attempt(work, entry)
        work.image_failure_event = None


@contextmanager
def channel(work):
    is_generation = work.purpose == "generate"
    if is_generation and getattr(work, "attempt_id", None) is None:
        work.attempt_id = uuid4().hex
    # Anonymous and private to the attempt. SIGKILL leaves the last checkpoint
    # readable by the parent without one credential-store rewrite per phase.
    try:
        temporary = tempfile.TemporaryFile()
    except OSError:
        # Diagnostics must not strand a claimed lease or stop a healthy job.
        _log.warning("image_worker_diagnostic_channel_unavailable")
        try:
            yield {}
        finally:
            _retain_parent_failure(work)
        return
    fd = temporary.fileno()
    work.diagnostic_fd = fd
    try:
        yield {"env": {**os.environ, _FD_ENV: str(fd),
                       REQUEST_ID_ENV: getattr(work, "sub2api_request_id", None) or ""}, "pass_fds": (fd,)}
    finally:
        # Diagnostic I/O must never replace a result, a worker fault or a pending exit.
        work.diagnostic_fd = None
        try:
            with temporary:
                log_worker_lock_timings(fd)
                if is_generation:
                    _flush_channel(work, fd)
        except Exception:
            _log.warning("image_worker_diagnostic_cleanup_failed")


def _flush_channel(work, fd):
    # Terminal account evidence can settle inside the child, whose
    # stderr is discarded. Forward its one sanitized event to the log.
    early = _read(fd, _MAX_FAULT, _STAGE_BYTES + _MAX_FAULT).split(b"\n", 1)
    if len(early) == 2:
        _log.warning("%s", early[0].decode("ascii", "replace"))
        with suppress(ValueError):
            _retain_attempt(work, json.loads(early[0]))
    retry = _read(fd, 512, _RETRY_OFFSET).split(b"\n", 1)
    if len(retry) == 2:
        _timing_log.info("%s", retry[0].decode("ascii", "replace"))
        with suppress(ValueError):
            entry = json.loads(retry[0])
            if entry.get("stage") == "stream":
                entry["poll"] = _read_record(fd, _POLL_BYTES, _POLL_OFFSET)
            _retain_attempt(work, entry)
    _retain_parent_failure(work)
    _log_timing(work, fd)


def attach(work):
    work.sub2api_request_id = request_id(os.environ.get(REQUEST_ID_ENV))
    value = os.environ.get(_FD_ENV, "")
    if value.isdecimal() and len(value) <= 10 and int(value) >= 3:
        work.diagnostic_fd = int(value)
        work.diagnostic_child = True


def _read(fd, size, offset):
    try:
        return os.pread(fd, size, offset)
    except OSError:
        return b""


def _write(fd, data, offset):
    with suppress(OSError):
        os.pwrite(fd, data, offset)


def _write_fault(fd, entry, offset):
    # Never let optional details overwrite the adjacent settlement or retry slot.
    record = entry.copy()
    for field in ("frames", "poll", "upstream", None):
        data = json.dumps(record, separators=(",", ":")).encode("ascii") + b"\n"
        if len(data) <= _MAX_FAULT:
            _write(fd, data, offset)
            return
        record.pop(field, None)


def checkpoint_poll(work):
    """Keep the latest safe snapshot even if the worker exits without capture()."""
    fd = getattr(work, "diagnostic_fd", None)
    if fd is not None:
        poll = safe_poll(getattr(work, "poll_evidence", None))
        data = json.dumps(poll, separators=(",", ":")).encode("ascii") + b"\n"
        if len(data) <= _POLL_BYTES:
            _write(fd, data, _POLL_OFFSET)


def _stream_snapshot(work):
    return safe_stream({**getattr(work, "upstream_evidence", {}),
                        "submit_trace_id": getattr(work, "upstream_submit_trace_id", None)})


def checkpoint_stream(work):
    fd = getattr(work, "diagnostic_fd", None)
    if fd is not None and getattr(work, "diagnostic_child", False):
        evidence = _stream_snapshot(work)
        data = json.dumps(evidence, separators=(",", ":")).encode("ascii") + b"\n"
        if len(data) <= _STREAM_BYTES:
            _write(fd, data, _STREAM_OFFSET)


def poll_retry(work, code, status, *, stage="poll"):
    if code not in CODES:
        return
    entry = {"event": "image_poll_retry", "stage": stage, "code": code, "observed_at": _observed_at()}
    if type(status) is int:
        entry["http_status"] = status
    if correlation := request_id(getattr(work, "sub2api_request_id", None)):
        entry["sub2api_request_id"] = correlation
    message = json.dumps(entry, separators=(",", ":"))
    fd = getattr(work, "diagnostic_fd", None)
    if getattr(work, "diagnostic_child", False) and fd is not None:
        _write(fd, message.encode("ascii") + b"\n", _RETRY_OFFSET)
    else:
        _log.info("%s", message)
        _retain_attempt(work, entry)


def timing(work, phase, seconds):
    if getattr(work, "purpose", None) != "generate":
        return
    durations = getattr(work, "image_timings", None)
    if durations is None:
        durations = work.image_timings = {}
    durations[phase] = durations.get(phase, 0.0) + max(0.0, seconds)
    if getattr(work, "diagnostic_child", False):
        fd = work.diagnostic_fd
        data = json.dumps(durations, separators=(",", ":")).encode("ascii")
        if len(data) < _TIMING_BYTES:
            _write(fd, data.ljust(_TIMING_BYTES, b" "), _TIMING_OFFSET)


@contextmanager
def measure(work, phase):
    started = time.monotonic()
    try:
        yield
    finally:
        timing(work, phase, time.monotonic() - started)


def _log_timing(work, fd):
    outcome = getattr(work, "image_outcome", None)
    if outcome is None or not hasattr(work, "image_route"):
        return
    with suppress(ValueError, UnicodeError):
        durations = json.loads(_read(fd, _TIMING_BYTES, _TIMING_OFFSET).strip(b" \x00") or b"{}")
        if not isinstance(durations, dict):
            return
        phases = TIMING_PHASES | {"stage_" + stage for stage in STAGES}
        entry = {"event": "image_worker_timing", "outcome": outcome,
                 "route": work.image_route, "output_format": work.image_format,
                 "lease": getattr(work, "image_lease", None),
                 "upscale": work.image_upscale, "child_timing_missing": not durations,
                 "timing_ms": {name: round(value * 1000, 2) for name, value in durations.items()
                               if name in phases and type(value) in (int, float) and 0 <= value < 86400}}
        entry["timing_ms"].update({name: round(value * 1000, 2)
                                   for name, value in getattr(work, "image_timings", {}).items()})
        if correlation := request_id(getattr(work, "sub2api_request_id", None)):
            entry["sub2api_request_id"] = correlation
        if sizes := getattr(work, "image_ipc_bytes", None):
            entry["ipc_bytes"] = sizes
        _timing_log.info("%s", json.dumps(entry, separators=(",", ":")))
        _retain_attempt(work, entry)


def edit_upload_timing(correlation, started, reference_count, bytes_read, *, reference_failure=None, wait_ms=0):
    entry = {"event": "image_edit_upload_timing",
             "outcome": "validated" if reference_count else "failed",
             "reference_count": reference_count, "bytes_read": bytes_read,
             "wait_ms": wait_ms,
             "duration_ms": round((time.monotonic() - started) * 1000, 2)}
    if correlation := request_id(correlation):
        entry["sub2api_request_id"] = correlation
    _timing_log.info("%s", json.dumps(entry, separators=(",", ":")))
    if reference_failure:
        entry["reference_failure"] = reference_failure
    retain_image_event(entry)


def image_request_result(route, requested, images, status, transport, code, elapsed, correlation, *,
                         stage=None, param=None):
    if status >= 400:
        outcome = "failed"
        code = code if isinstance(code, str) and code in PUBLIC_IMAGE_ERRORS else "http_error"
    else:
        outcome = "complete" if images == requested else "partial"
    entry = {"event": "image_request_result", "route": route, "requested_images": requested,
             "response_images": images, "outcome": outcome, "http_status": status,
             "error_code": code, "transport": transport, "duration_ms": round(elapsed * 1000, 2)}
    if status >= 400 and stage in ("edit_upload", "dispatch", "response", "validate"):
        if code != "server_busy":  # Capacity diagnostics supply the precise admission reason.
            entry["request_stage"] = stage
        if param:
            entry["error_param"] = param
    if correlation := request_id(correlation):
        entry["sub2api_request_id"] = correlation
    _timing_log.info("%s", json.dumps(entry, separators=(",", ":")))
    retain_image_event(entry)


def current_stage(work):
    fd = getattr(work, "diagnostic_fd", None)
    if fd is not None:
        raw = _read(fd, _STAGE_BYTES, 0).rstrip(b" ").decode("ascii", "replace")
        if raw in STAGES:
            return raw
    return getattr(work, "diagnostic_stage", "unknown")


def enter(work, stage):
    if (getattr(work, "purpose", None) != "generate" or stage not in STAGES
            or stage == getattr(work, "diagnostic_stage", None)):
        return
    now = time.monotonic()
    previous_start = getattr(work, "diagnostic_stage_started", None)
    if previous_start is not None:
        timing(work, "stage_" + work.diagnostic_stage, now - previous_start)
    work.diagnostic_stage = stage
    work.diagnostic_stage_started = now
    fd = getattr(work, "diagnostic_fd", None)
    if fd is not None:
        _write(fd, stage.encode("ascii").ljust(_STAGE_BYTES), 0)


def _read_record(fd, size, offset):
    raw = _read(fd, size, offset).partition(b"\n")[0]
    try:
        value = json.loads(raw) if raw else {}
        return value if isinstance(value, dict) else {}
    except (UnicodeError, ValueError, RecursionError):
        return {}


def _fault(work):
    fd = getattr(work, "diagnostic_fd", None)
    if fd is None:
        return getattr(work, "diagnostic_fault", {})
    return _read_record(fd, _MAX_FAULT, _STAGE_BYTES)


def result_error(work):
    reason = _fault(work).get("terminal_reason")
    return ImageResultError(reason) if reason in RESULT_ERROR_CODES else RuntimeError("Image worker returned no image")


def poll_timeout_after_tool(work, diagnostic):
    fault = _fault(work)
    evidence = fault.get("upstream")
    return (diagnostic["stage"] == fault.get("stage") == "poll"
            and diagnostic["code"] == fault.get("code") == "upstream_timeout"
            and isinstance(evidence, dict) and evidence.get("tool_invoked") is True)


def _name(value):
    return value if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,95}", value) else "unknown"


def capture(work, exc, *, stage=None, code=None, status=None, terminal_reason=None):
    if getattr(work, "purpose", None) != "generate" or _fault(work):
        return
    stage = stage if stage in STAGES else current_stage(work)
    if (started := getattr(work, "diagnostic_stage_started", None)) is not None:
        timing(work, "stage_" + work.diagnostic_stage, time.monotonic() - started)
        work.diagnostic_stage_started = None
    record = {"stage": stage, "code": code if code in CODES else "worker_failed", "observed_at": _observed_at()}
    if upstream := _stream_snapshot(work):
        record["upstream"] = upstream
    if terminal_reason is not None:
        record["terminal_reason"] = terminal_reason
    if type(status) is int and 100 <= status <= 599:
        record["http_status"] = status
    # Keep locations only. Formatting exceptions or frames can include a
    # response body, prompt, source line, or local variables.
    if exc is not None:
        record["exception"] = _name(type(exc).__name__)
        origin = exc
        for _ in range(5):
            cause = origin.__cause__ or (None if origin.__suppress_context__ else origin.__context__)
            if cause is None or cause is origin:
                break
            origin = cause
        if origin is not exc:
            record["cause"] = _name(type(origin).__name__)
        if origin.__traceback__:
            locations = traceback.walk_tb(origin.__traceback__)
        else:
            # A typed HTTP failure may be recorded at its detection site before raise.
            locations = reversed(list(islice(traceback.walk_stack(sys._getframe(1)), 5)))
        frames = []
        for frame, line in locations:
            func = frame.f_code
            filename = Path(func.co_filename).name
            if re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]{0,95}\.py", filename):
                frames.append([filename, _name(func.co_name), line])
        record["frames"] = frames[-5:]
    fd = getattr(work, "diagnostic_fd", None)
    if fd is None:
        work.diagnostic_fault = record
    else:
        _write_fault(fd, record, _STAGE_BYTES)


def valid(value):
    return (isinstance(value, dict) and value.keys() == {"id", "stage", "code"}
            and isinstance(value["id"], str) and re.fullmatch("[a-f0-9]{32}", value["id"])
            and isinstance(value["stage"], str) and value["stage"] in STAGES
            and isinstance(value["code"], str) and value["code"] in CODES)


def failure(lease, code, work=None, exit_code=None, *, report=True):
    fault = _fault(work)
    issue = lease.get("usage_error", {})
    reason = issue.get("code") or fault.get("code")
    if reason not in CODES or reason == "worker_failed":
        reason = code if code in CODES else "worker_failed"
    if reason == "no_image":
        reason = RESULT_ERROR_CODES.get(fault.get("terminal_reason"), reason)
    stage = issue.get("stage") or fault.get("stage") or current_stage(work)
    if issue and issue["code"] == fault.get("code"):
        stage = fault.get("stage") or stage
    if stage not in STAGES:
        stage = "unknown"
    diagnostic = {"id": lease.get("diagnostic_id") or uuid4().hex, "stage": stage, "code": reason}
    status = issue.get("http_status") if issue else fault.get("http_status")
    if not report:
        return diagnostic, status
    entry = {"event": "image_worker_failure", **diagnostic, "version": __version__}
    if correlation := request_id(getattr(work, "sub2api_request_id", None)):
        entry["sub2api_request_id"] = correlation
    revision = os.environ.get("CGIMG_SOURCE_REVISION", "")
    if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}", revision):
        entry["revision"] = revision
    if type(exit_code) is int:
        entry["exit_code"] = exit_code
    if status is not None:
        entry["http_status"] = status
    for key in ("exception", "cause", "frames", "terminal_reason", "observed_at"):
        if key in fault:
            entry[key] = fault[key]
    fd = getattr(work, "diagnostic_fd", None)
    upstream = safe_stream(fault.get("upstream"))
    if fd is not None:
        latest = safe_stream(_read_record(fd, _STREAM_BYTES, _STREAM_OFFSET))
        upstream = {**latest, **upstream}
    if upstream:
        entry["upstream"] = upstream
    poll = safe_poll(getattr(work, "poll_evidence", None))
    if not poll and fd is not None:
        poll = safe_poll(_read_record(fd, _POLL_BYTES, _POLL_OFFSET))
    if poll:
        entry["poll"] = poll
    entry["attribution"] = attribution(entry)
    if getattr(work, "diagnostic_child", False):
        _write_fault(work.diagnostic_fd, entry, _STAGE_BYTES + _MAX_FAULT)
    else:
        _log.warning("%s", json.dumps(entry, separators=(",", ":")))
        # The parent can settle while holding the account store lock. Write
        # to the rotating log only when its diagnostic channel closes.
        if getattr(work, "purpose", None) == "generate":
            work.image_failure_event = entry
    return diagnostic, status
