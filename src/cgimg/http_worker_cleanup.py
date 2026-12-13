"""One owner per child. A late exit must keep its slot until finalization."""
from concurrent.futures import Future
from dataclasses import dataclass, field
import logging
import subprocess
import threading
import time

_log = logging.getLogger(__name__)
_TERMINATE_GRACE = 0.1
_CLEANUP_TIMEOUT = 1.0
process_lock = threading.Condition()
processes = {}


@dataclass
class Child:
    process: subprocess.Popen
    cancelled: bool = False
    pending: bool = False
    finalizing: bool = False
    exited: threading.Event = field(default_factory=threading.Event)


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


def _report_pending():
    with process_lock:
        registered = len(processes)
        pending = sum(child.pending and not child.finalizing for child in processes.values())
        finishing = sum(child.finalizing for child in processes.values())
    _log.warning("image_worker_cleanup registered=%d pending=%d finalizing=%d", registered, pending, finishing)


class PendingExit(RuntimeError):
    """The request may finish, but the child and reservation still have an owner."""

    def __init__(self, key, child, finish):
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
            args = (self.key, self.child, self.finish, self.done)
            threading.Thread(target=_reap, args=args, name="image-worker-reap", daemon=True).start()
        except RuntimeError:
            _log.error("image_worker_reaper_unavailable")


def _reap(key, child, finish, done):
    process = child.process
    while not _wait(process, 1.0):
        _signal(process, force=True)
        time.sleep(0.1)
    with process_lock:
        child.finalizing = True
        child.exited.set()
    _report_pending()
    try:
        finish(process.returncode)
    except Exception:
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
