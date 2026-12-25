"""One owner per child. A late exit must keep its slot until finalization."""
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, field
import logging
import subprocess
import threading
import time

from cgimg.http_account_lock_timing import measure_pool_timing
from cgimg.http_capacity import PreSubmissionRejection
from cgimg.http_release import admitted_context
from cgimg.http_settlement import settlement_event

_log = logging.getLogger(__name__)
_TERMINATE_GRACE = 0.1
_CLEANUP_TIMEOUT = 1.0
process_lock = threading.Condition()
processes = {}
_settlement_failures = 0
_legacy_workers = 0


@dataclass
class Child:
    process: subprocess.Popen
    cancelled: bool = False
    pending: bool = False
    finalizing: bool = False
    exited: threading.Event = field(default_factory=threading.Event)
    timing_operation: str = "managed_worker"


def _signal(process, *, force):
    try:
        if force:
            process.kill()
        else:
            process.terminate()
    except ProcessLookupError:
        pass
    except OSError:
        _log.warning("image_worker_signal_failed")


def _wait(process, timeout):
    if process.returncode is not None:
        return True
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return False
    except OSError:
        _log.warning("image_worker_wait_failed")
        return False
    return True


def cancel_managed(account_id, lease_id):
    with process_lock:
        child = processes.get((account_id, lease_id))
        if child is None or child.cancelled or child.pending or child.exited.is_set():
            return
        child.cancelled = True
    # The owner may be blocked in communicate. Never wait under the registry lock.
    process = child.process
    if process.returncode is None:
        _signal(process, force=False)
        if not child.exited.wait(_TERMINATE_GRACE):
            _signal(process, force=True)


def stop_child(process, *, force):
    deadline = time.monotonic() + _CLEANUP_TIMEOUT
    try:
        if process.returncode is None:
            _signal(process, force=force)
            grace = min(_TERMINATE_GRACE, max(0.0, deadline - time.monotonic()))
            if not force and not _wait(process, grace):
                _signal(process, force=True)
        return _wait(process, max(0.0, deadline - time.monotonic()))
    finally:
        for pipe in (getattr(process, "stdin", None), getattr(process, "stdout", None)):
            if pipe is not None:
                try:
                    pipe.close()
                except (OSError, ValueError):
                    _log.warning("image_worker_pipe_close_failed")


def unregister(key, child):
    with process_lock:
        if processes.get(key) is child:
            del processes[key]
            process_lock.notify_all()


def worker_activity():
    with process_lock:
        return {"legacy_workers": _legacy_workers, "managed_workers": len(processes),
                "pending_exits": sum(child.pending and not child.finalizing for child in processes.values()),
                "finalizing_workers": sum(child.finalizing for child in processes.values()),
                "settlement_failures": _settlement_failures}


@contextmanager
def legacy_worker():
    global _legacy_workers
    with process_lock:
        _legacy_workers += 1
    try:
        yield
    finally:
        with process_lock:
            _legacy_workers -= 1


def record_settlement_failure(sqlite=None):
    global _settlement_failures
    if sqlite is not None:
        ledger, attempt = sqlite
        ledger.settlements.record(attempt)
        return
    with process_lock:
        _settlement_failures += 1
    settlement_event("image_worker_settlement_failed")


def _report_pending():
    counts = worker_activity()
    _log.warning("image_worker_cleanup registered=%d pending=%d finalizing=%d",
                 counts["managed_workers"], counts["pending_exits"], counts["finalizing_workers"])


class PendingExit(RuntimeError):
    """The request may finish, but the child and reservation still have an owner."""

    def __init__(self, key, child, finish, *, sqlite=None):
        self.sqlite = sqlite
        super().__init__("Worker exit not confirmed")
        self.done = Future()
        self.key = key
        self.child = child
        self.finish = finish
        with process_lock:
            child.pending = True

    def start(self):
        # Only used when even the post-kill wait expired. Each pending child keeps
        # its own slot, so a slow finalizer cannot block reaping its siblings.
        _report_pending()
        try:
            # Keep the exception traceback and the original request out of the thread.
            args = (_reap, self.key, self.child, self.finish, self.done, self.sqlite)
            threading.Thread(target=admitted_context().run, args=args, name="image-worker-reap", daemon=True).start()
        except RuntimeError:
            _log.error("image_worker_reaper_unavailable")


def _reap(key, child, finish, done, sqlite):
    process = child.process
    with measure_pool_timing(child.timing_operation, phase="deferred_exit_wait"):
        while not _wait(process, 1.0):
            _signal(process, force=True)
            time.sleep(0.1)
    with process_lock:
        child.finalizing = True
        child.exited.set()
    _report_pending()
    try:
        finish(process.returncode)
    except PreSubmissionRejection:
        pass
    except Exception:
        record_settlement_failure(sqlite)
        _log.error("image_worker_deferred_finish_failed")
    finally:
        try:
            done.set_result(None)
        finally:
            unregister(key, child)
            _report_pending()


def drain_pending():
    with process_lock:
        if process_lock.wait_for(lambda: not processes, timeout=_CLEANUP_TIMEOUT):
            return True
    _report_pending()
    _log.error("image_worker_shutdown_incomplete")
    return False
