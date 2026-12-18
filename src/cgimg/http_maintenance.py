"""One low-frequency maintenance worker, sharing persistent account leases."""
from __future__ import annotations

from contextlib import nullcontext
import logging
import threading
import time

from cgimg import http_dispatch, http_managed
from cgimg.http_release import maintenance_claim


SUCCESS_START_INTERVAL = 15


class Maintenance:
    def __init__(self, release_gate=None, *, sqlite_writer=None):
        self.release_gate = release_gate
        self.sqlite_writer = sqlite_writer
        self.stop_event = threading.Event()
        self.current = None
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._run, name="account-maintenance", daemon=True)

    def start(self):
        self.thread.start()

    def _run(self):
        next_start = 0.0
        while not self.stop_event.is_set():
            if self.stop_event.wait(max(0, next_start - time.monotonic())):
                return
            if self.sqlite_writer is not None:
                next_start = self._maintain_sqlite()
                continue
            admission = self.release_gate.enter("maintenance") if self.release_gate else nullcontext(True)
            with admission as accepted:
                if accepted:
                    next_start = self._maintain()
                    if next_start:
                        continue
            self.stop_event.wait(5)

    def _maintain_sqlite(self):
        from cgimg.http_sqlite_maintenance_process import run_quota_recheck

        started = time.monotonic()
        try:
            applied = run_quota_recheck(self.sqlite_writer, stop_event=self.stop_event)
        except Exception:
            logging.getLogger(__name__).warning("sqlite_quota_maintenance_retry")
            return time.monotonic() + 60
        return started + SUCCESS_START_INTERVAL if applied else time.monotonic() + 5

    def _maintain(self):
        try:
            with maintenance_claim():
                work = http_managed.claim_maintenance()
            if work is None:
                return 0.0
            next_start = time.monotonic() + 60
            work.stop_event = self.stop_event
            with self.lock:
                self.current = work
            if self.stop_event.is_set():
                try:
                    http_managed.release(work)
                except Exception:
                    http_dispatch.record_settlement_failure()
                    raise
            else:
                started = time.monotonic()
                http_dispatch.run_managed(work, timeout=210)
                next_start = started + SUCCESS_START_INTERVAL
        except http_dispatch.PendingExit as pending:
            while not pending.done.done() and not self.stop_event.wait(1):
                pass
        except Exception:
            next_start = time.monotonic() + 60
        finally:
            with self.lock:
                self.current = None
        return next_start

    def close(self):
        self.stop_event.set()
        with self.lock:
            current = self.current
        if current:
            http_dispatch.cancel_managed(current.account_id, current.lease_id)
        self.thread.join(timeout=2)
        if self.thread.is_alive():
            logging.getLogger(__name__).error("image_maintenance_shutdown_incomplete")
            return False
        return True
