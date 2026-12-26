"""Track failed finalizers on their original ledger, without retaining requests."""
from contextlib import suppress
from itertools import islice
import json
import logging
from threading import Lock

from cgimg.http_event_log import retain_image_event
from cgimg.http_release import admitted_context

_log = logging.getLogger("uvicorn.error")


def settlement_event(event, attempt=None, **fields):
    # Local attempt IDs stay in the private event archive.
    with suppress(Exception):
        level = logging.INFO if event == "image_worker_settlement_recovered" else logging.ERROR
        _log.log(level, "%s", json.dumps({"event": event, **fields}, separators=(",", ":")))
    with suppress(Exception):
        retain_image_event({"event": event, "attempt_id": attempt and attempt.attempt_id, **fields})


class SettlementFailures:
    def __init__(self):
        self._lock = Lock()
        self._pending = {}
        self._total = 0

    def __reduce__(self):
        # Spawned processes need their own lock. Never transfer or discard finalizer ownership.
        with self._lock:
            if self._total:
                raise TypeError("Settlement history belongs to its original process")
            return type(self), ()

    def record(self, attempt):
        # Called only by the owner after confirmed exit or confirmed no-start.
        with self._lock:
            self._pending.setdefault(attempt, admitted_context())
            self._total += 1
            pending = len(self._pending)
        settlement_event("image_worker_settlement_failed", attempt, pending=pending)

    def counts(self):
        with self._lock:
            return len(self._pending), self._total

    def retry(self, ledger):
        from cgimg.http_sqlite_recovery import reconcile_exited_generation

        # Single lifespan consumer. Rotate a small batch to bound writer contention.
        with self._lock:
            batch = list(islice(self._pending.items(), 4))
            for attempt, context in batch:
                self._pending.pop(attempt)
                self._pending[attempt] = context
        for attempt, context in batch:
            try:
                result = context.run(reconcile_exited_generation, ledger, attempt)
            except Exception:
                # The next pass must still visit other attempts. Never log exception data.
                continue
            if result:
                with self._lock:
                    del self._pending[attempt]
                settlement_event("image_worker_settlement_recovered", attempt, settlement=result)
