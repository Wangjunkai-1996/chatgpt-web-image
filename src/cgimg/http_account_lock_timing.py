"""Account store timings and bounded histograms from all completed observations."""
from bisect import bisect_left
from datetime import UTC, datetime
import json
import logging
import os
import struct
from collections import Counter
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from itertools import count
from threading import Lock
from time import monotonic_ns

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
_OPERATIONS = (*LOCK_OPERATIONS, "account_file", "select_pool", "ready_pool", "json_save",
               "reserve_initial", "reserve_continuation", "legacy_worker", "managed_worker", "maintenance_worker",
               "sqlite_claim_generation", "sqlite_generation_status", "sqlite_submit_intent", "sqlite_confirm_debit",
               "sqlite_confirm_rejection", "sqlite_finish_generation", "sqlite_ledger",
               "sqlite_candidate_selection", "sqlite_read_transaction", "sqlite_write_transaction")
_PHASES = (
    "lock_wait", "lock_hold", "mutex_wait", "total",
    "spawn", "exit_wait", "cleanup_wait", "deferred_exit_wait", "settlement",
    "connect", "begin", "verify", "transaction_body", "commit",
)
_OUTCOMES = ("ok", "busy", "error")
_BOUNDS_MS = (
    1, 2, 5, 10, 25, 50, 75, 100, 150, 250, 500, 1000, 5000,
    10_000, 30_000, 60_000, 120_000, 300_000, 900_000,
)
_BUCKETS = len(_BOUNDS_MS) + 1
_HISTOGRAM_OFFSET = LOCK_TIMING_OFFSET + _ROWS * _RECORD.size
_COUNT = struct.Struct("<Q")
_HISTOGRAM_SIZE = len(_OPERATIONS) * len(_PHASES) * len(_OUTCOMES) * _BUCKETS * _COUNT.size
_histogram_lock = Lock()
_histogram = Counter()
_pending_timings = ContextVar("pending_pool_timings", default=None)


def _worker_fd():
    value = os.environ.get(DIAGNOSTIC_FD_ENV, "")
    if value.isascii() and value.isdecimal() and len(value) <= 10 and int(value) >= 3:
        return int(value)


def record_pool_timing(operation, phase, elapsed_ms, outcome="ok"):
    """Record only fixed labels and keep diagnostics off the failure path."""
    with suppress(Exception):
        if (pending := _pending_timings.get()) is not None:
            pending.append((operation, phase, elapsed_ms, outcome))
            return
        series = ((_OPERATIONS.index(operation) * len(_PHASES) + _PHASES.index(phase))
                  * len(_OUTCOMES) + _OUTCOMES.index(outcome))
        bucket = series * _BUCKETS + bisect_left(_BOUNDS_MS, elapsed_ms)
        with _histogram_lock:
            if (fd := _worker_fd()) is None:
                _histogram[bucket] += 1
            else:
                # Write the completed sample to the anonymous diagnostic file immediately.
                offset = _HISTOGRAM_OFFSET + bucket * _COUNT.size
                raw = os.pread(fd, _COUNT.size, offset)
                previous, = _COUNT.unpack(raw.ljust(_COUNT.size, b"\0"))
                os.pwrite(fd, _COUNT.pack(previous + 1), offset)


@contextmanager
def defer_pool_timings():
    """Keep diagnostic I/O outside the account-file lock."""
    pending = []
    token = _pending_timings.set(pending)
    try:
        yield
    finally:
        _pending_timings.reset(token)
        for sample in pending:
            record_pool_timing(*sample)


def pool_timing_snapshot():
    """Cumulative histogram counts for the current parent process."""
    with _histogram_lock:
        counts = _histogram.copy()
    rows = []
    for series in sorted({bucket // _BUCKETS for bucket in counts}):
        phase, outcome = divmod(series, len(_OUTCOMES))
        operation, phase = divmod(phase, len(_PHASES))
        buckets = [counts[series * _BUCKETS + i] for i in range(_BUCKETS)]
        rows.append({"operation": _OPERATIONS[operation], "phase": _PHASES[phase],
                     "outcome": _OUTCOMES[outcome], "count": sum(buckets), "buckets": buckets})
    return {"upper_bounds_ms": list(_BOUNDS_MS), "series": rows}


@contextmanager
def measure_pool_timing(operation, *, phase="total", busy_error=()):
    started = monotonic_ns()
    outcome = "error"
    try:
        yield
        outcome = "ok"
    except busy_error:
        outcome = "busy"
        raise
    finally:
        record_pool_timing(operation, phase, (monotonic_ns() - started) / 1_000_000, outcome)


@contextmanager
def measure_dispatch_mutex(mutex, operation):
    started = monotonic_ns()
    acquired = None
    try:
        with mutex:
            acquired = monotonic_ns()
            yield
    finally:
        if acquired is None:
            record_pool_timing(operation, "mutex_wait", (monotonic_ns() - started) / 1_000_000, "error")
        else:
            record_pool_timing(operation, "mutex_wait", (acquired - started) / 1_000_000)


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
    if (fd := _worker_fd()) is not None:
        row = _RECORD.pack(LOCK_OPERATIONS.index(operation) + 1, wait_ms, hold_ms, released)
        offset = LOCK_TIMING_OFFSET + next(_sequence) % _ROWS * _RECORD.size
        with suppress(OSError):
            os.pwrite(fd, row, offset)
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
    with suppress(OSError):
        data = os.pread(fd, _HISTOGRAM_SIZE, _HISTOGRAM_OFFSET)
        counts = Counter({i: value for i, (value,) in enumerate(
            _COUNT.iter_unpack(data[:len(data) // _COUNT.size * _COUNT.size])) if value})
        with _histogram_lock:
            _histogram.update(counts)
