"""One low-frequency maintenance worker, sharing persistent account leases."""
from __future__ import annotations

import threading
import time

from cgimg import http_dispatch, http_managed


class Maintenance:
    def __init__(self):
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
            try:
                work = http_managed.claim_maintenance()
                if work is None:
                    self.stop_event.wait(5)
                    continue
                next_start = time.monotonic() + 60
                with self.lock:
                    self.current = work
                if self.stop_event.is_set():
                    http_managed.release(work)
                    return
                http_dispatch.run_managed(work, timeout=210)
            except Exception:
                # Bodies, tokens, URLs and exception strings are deliberately omitted.
                next_start = time.monotonic() + 60
            finally:
                with self.lock:
                    self.current = None

    def close(self):
        self.stop_event.set()
        with self.lock:
            if self.current:
                http_dispatch.cancel_managed(self.current.account_id, self.current.lease_id)
        self.thread.join(timeout=2)
