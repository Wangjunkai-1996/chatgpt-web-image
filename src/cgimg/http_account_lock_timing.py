"""Bounded lock timings using the worker's existing anonymous diagnostic file."""
from datetime import UTC, datetime
import json
import logging
import os
import struct
from contextlib import suppress
from itertools import count

DIAGNOSTIC_FD_ENV = "CGIMG_DIAGNOSTIC_FD"
# The other worker diagnostics use the first 64 KiB of the file.
LOCK_TIMING_OFFSET = 64 * 1024
_RECORD = struct.Struct("<Bddd")
_ROWS = 16
_sequence = count()
_log = logging.getLogger("uvicorn.error")
LOCK_OPERATIONS = (
    "query_managed_accounts", "receive_managed_account", "claim_generation", "claim_maintenance",
    "check_managed_lease", "release_managed_lease", "finish_generation", "claim_legacy_account",
    "release_legacy_account", "cooldown_account", "open_managed_lease", "read_managed_lease",
    "read_last_image_identity", "check_image_submission", "mark_image_submission", "rotate_managed_credentials",
    "complete_validation", "complete_maintenance", "complete_generation_preflight", "record_generation_usage",
    "record_managed_issue", "bind_legacy_account", "read_legacy_account", "save_legacy_account",
)


def _emit(operation, wait_ms, hold_ms, released):
    with suppress(Exception):
        acquired = released - hold_ms / 1000
        event = {"event": "image_account_lock_timing", "operation": operation,
                 "wait_ms": round(wait_ms, 3), "hold_ms": round(hold_ms, 3),
                 "lock_acquired_at": datetime.fromtimestamp(acquired, UTC).isoformat(timespec="milliseconds"),
                 "lock_released_at": datetime.fromtimestamp(released, UTC).isoformat(timespec="milliseconds")}
        _log.info("%s", json.dumps(event, separators=(",", ":")))


def record_lock_timing(operation, wait_ms, hold_ms, released):
    if operation not in LOCK_OPERATIONS:
        return
    value = os.environ.get(DIAGNOSTIC_FD_ENV, "")
    if value.isascii() and value.isdecimal() and len(value) <= 10 and int(value) >= 3:
        row = _RECORD.pack(LOCK_OPERATIONS.index(operation) + 1, wait_ms, hold_ms, released)
        offset = LOCK_TIMING_OFFSET + next(_sequence) % _ROWS * _RECORD.size
        with suppress(OSError):
            os.pwrite(int(value), row, offset)
    else:
        _emit(operation, wait_ms, hold_ms, released)


def log_worker_lock_timings(fd):
    with suppress(OSError):
        data = os.pread(fd, _ROWS * _RECORD.size, LOCK_TIMING_OFFSET)
        rows = _RECORD.iter_unpack(data[:len(data) // _RECORD.size * _RECORD.size])
        for index, wait_ms, hold_ms, released in sorted(rows, key=lambda row: row[3]):
            if (1 <= index <= len(LOCK_OPERATIONS) and 0 <= wait_ms <= 86_400_000
                    and 0 <= hold_ms <= 86_400_000 and released > 0):
                _emit(LOCK_OPERATIONS[index - 1], wait_ms, hold_ms, released)
