"""Retain bounded request timing records independently of the container log."""
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from cgimg.http_image_trace import request_id

_log = logging.getLogger(__name__)
_file_log = logging.getLogger("cgimg.image_events")
_file_log.propagate = False
_file_log.setLevel(logging.INFO)
_MAX_BYTES = 10 * 1024 * 1024
_FIELDS = {
    "image_request_admission": (
        "cohort", "requested_images", "batch_concurrency", "max_wave_size",
        "initial_wait_ms", "continuation_wait_ms", "pool_lock_wait_ms",
    ),
    "image_admission_rejected": ("reason", "active_workers", "max_workers"),
    "image_request_result": (
        "route", "requested_images", "response_images", "outcome", "http_status",
        "error_code", "transport", "duration_ms",
    ),
    "image_worker_timing": ("route", "outcome", "upscale", "child_timing_missing", "timing_ms"),
    "image_worker_failure": ("stage", "code", "http_status", "terminal_reason"),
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
        handler = RotatingFileHandler(path / "events.jsonl", maxBytes=_MAX_BYTES, backupCount=3,
                                      encoding="utf-8")
    except OSError as exc:
        _log.warning("image_event_log_unavailable (%s)", type(exc).__name__)
        yield
        return
    _file_log.addHandler(handler)
    try:
        yield
    finally:
        _file_log.removeHandler(handler)
        handler.close()


def retain_image_event(entry):
    if not _file_log.handlers or not isinstance(entry, dict):
        return
    event = entry.get("event")
    fields = _FIELDS.get(event) if isinstance(event, str) else None
    if fields is None:
        return
    record = {"at": datetime.now(UTC).isoformat(timespec="milliseconds"), "event": event}
    if correlation := request_id(entry.get("sub2api_request_id")):
        record["sub2api_request_id"] = correlation
    record.update((field, entry[field]) for field in fields if field in entry)
    with suppress(TypeError, ValueError):
        _file_log.info("%s", json.dumps(record, separators=(",", ":")))
