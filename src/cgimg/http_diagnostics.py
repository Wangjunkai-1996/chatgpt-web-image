"""Private, bounded failure evidence shared by one managed worker and its parent."""
from contextlib import contextmanager, suppress
import json
import logging
import os
from pathlib import Path
import re
import sys
import tempfile
import traceback
from itertools import islice
from uuid import uuid4

from cgimg import __version__
from cgimg.http_managed_schema import OBSERVATION_CODES, OBSERVATION_STAGES

LOCAL_CODES = {"worker_timeout", "worker_failed", "lease_revoked", "invalid_image",
               "no_image", "worker_interrupted", "upscale_failed"}
CODES = LOCAL_CODES | OBSERVATION_CODES | {
    "upstream_connection_error", "upstream_stream_error", "upstream_response_invalid",
    "upstream_transport_error", "upstream_http_error", "local_processing_error",
    "worker_start_failed", "worker_protocol_error",
}
STAGES = OBSERVATION_STAGES | {"unknown", "prepare", "upload", "stream", "process"}
_FD_ENV = "CGIMG_DIAGNOSTIC_FD"
_STAGE_BYTES = 16
_MAX_FAULT = 4096
_log = logging.getLogger(__name__)


@contextmanager
def channel(work):
    if work.purpose != "generate":
        yield {}
        return
    # Anonymous and private to the attempt. SIGKILL leaves the last checkpoint
    # readable by the parent without one credential-store rewrite per phase.
    try:
        temporary = tempfile.TemporaryFile()
    except OSError:
        # Diagnostics must not strand a claimed lease or stop a healthy job.
        _log.warning("image_worker_diagnostic_channel_unavailable")
        yield {}
        return
    with temporary as file:
        fd = file.fileno()
        work.diagnostic_fd = fd
        try:
            yield {"env": {**os.environ, _FD_ENV: str(fd)}, "pass_fds": (fd,)}
        finally:
            # Terminal account evidence can settle inside the child, whose
            # stderr is discarded. Forward its one sanitized event to the log.
            early = _read(fd, _MAX_FAULT, _STAGE_BYTES + _MAX_FAULT)
            if early.endswith(b"\n"):
                _log.warning("%s", early.rstrip().decode("ascii"))
            work.diagnostic_fd = None


def attach(work):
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
    work.diagnostic_stage = stage
    fd = getattr(work, "diagnostic_fd", None)
    if fd is not None:
        _write(fd, stage.encode("ascii").ljust(_STAGE_BYTES), 0)


def _fault(work):
    fd = getattr(work, "diagnostic_fd", None)
    if fd is None:
        return getattr(work, "diagnostic_fault", {})
    raw = _read(fd, _MAX_FAULT, _STAGE_BYTES).partition(b"\n")[0]
    try:
        value = json.loads(raw) if raw else {}
        return value if isinstance(value, dict) else {}
    except (UnicodeError, ValueError):
        return {}


def _name(value):
    return value if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,95}", value) else "unknown"


def capture(work, exc, *, stage=None, code=None, status=None):
    if getattr(work, "purpose", None) != "generate" or _fault(work):
        return
    stage = stage if stage in STAGES else current_stage(work)
    record = {"stage": stage, "code": code if code in CODES else "worker_failed",
              "exception": _name(type(exc).__name__)}
    if type(status) is int and 100 <= status <= 599:
        record["http_status"] = status
    # Keep locations only. Formatting exceptions or frames can include a
    # response body, prompt, source line, or local variables.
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
        _write(fd, json.dumps(record).encode("ascii") + b"\n", _STAGE_BYTES)


def valid(value):
    return (isinstance(value, dict) and value.keys() == {"id", "stage", "code"}
            and isinstance(value["id"], str) and re.fullmatch("[a-f0-9]{32}", value["id"])
            and isinstance(value["stage"], str) and value["stage"] in STAGES
            and isinstance(value["code"], str) and value["code"] in CODES)


def failure(lease, code, work=None, exit_code=None):
    fault = _fault(work)
    issue = lease.get("usage_error", {})
    reason = issue.get("code") or fault.get("code")
    if reason not in CODES or reason == "worker_failed":
        reason = code if code in CODES else "worker_failed"
    stage = issue.get("stage") or fault.get("stage") or current_stage(work)
    if issue and issue["code"] == fault.get("code"):
        stage = fault.get("stage") or stage
    if stage not in STAGES:
        stage = "unknown"
    diagnostic = {"id": lease.get("diagnostic_id") or uuid4().hex, "stage": stage, "code": reason}
    status = issue.get("http_status") if issue else fault.get("http_status")
    entry = {"event": "image_worker_failure", **diagnostic, "version": __version__}
    revision = os.environ.get("CGIMG_SOURCE_REVISION", "")
    if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}", revision):
        entry["revision"] = revision
    if type(exit_code) is int:
        entry["exit_code"] = exit_code
    if status is not None:
        entry["http_status"] = status
    for key in ("exception", "cause", "frames"):
        if key in fault:
            entry[key] = fault[key]
    message = json.dumps(entry, separators=(",", ":"))
    if getattr(work, "diagnostic_child", False):
        _write(work.diagnostic_fd, message.encode("ascii") + b"\n", _STAGE_BYTES + _MAX_FAULT)
    else:
        _log.warning("%s", message)
    return diagnostic, status
