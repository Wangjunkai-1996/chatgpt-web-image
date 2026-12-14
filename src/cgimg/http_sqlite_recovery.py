"""Recover durable attempts before a replacement SQLite instance admits work."""
from contextlib import contextmanager, suppress
from dataclasses import dataclass
import time

from cgimg.http_event_log import retain_image_event
from cgimg.http_sqlite_generation import finish_generation, generation_status, pending_generations
from cgimg.http_sqlite_ledger import LedgerUnavailable


@dataclass(frozen=True)
class RecoverySummary:
    not_sent: int
    rejected: int
    used: int
    pending: int
    maintenance_released: int = 0


@contextmanager
def recover_sqlite_instance(ledger, *, clock=time.time):
    """Keep the instance lock active after recovery so new workers inherit it."""
    gate = ledger._write_gate
    if gate is None:
        raise LedgerUnavailable("SQLite worker recovery requires the release permit")

    # An orphaned worker retains the same open file description until exit.
    # The operator must preserve the instance lock inode across replacements.
    with gate.instance(require_existing=True), ledger.keep_wal_open():
        with gate.write():
            pass
        counts = {"not_sent": 0, "rejected": 0, "used": 0, "pending": 0}
        for attempt in pending_generations(ledger):
            status = generation_status(ledger, attempt)
            if status is None or status.finished_at is not None:
                raise LedgerUnavailable("Pending SQLite generation is inconsistent")
            outcome = None
            failure_code = None
            if not status.evidence_conflicted and not status.refresh_pending:
                if status.submit_intent_at is None:
                    if status.confirmed_rejection_at is None and status.confirmed_debit_at is None:
                        outcome = "not_sent"
                elif status.confirmed_rejection_at is not None:
                    outcome = "rejected"
                elif status.confirmed_debit_at is not None:
                    outcome = "used"
                    # A pending attempt contains no confirmation of parent delivery.
                    failure_code = "lease_revoked" if status.submission_blocked else "worker_interrupted"
            if outcome and finish_generation(ledger, attempt, outcome, worker_exited=True,
                                             failure_code=failure_code, clock=clock):
                counts[outcome] += 1
            else:
                counts["pending"] += 1
                if status.evidence_conflicted:
                    reason = "evidence_conflict"
                elif status.refresh_pending:
                    reason = "refresh_outcome_unknown"
                elif outcome is None and status.submit_intent_at is not None:
                    reason = "submission_outcome_unknown"
                else:
                    reason = "settlement_not_confirmed"
                with suppress(Exception):
                    retain_image_event({"event": "image_attempt_recovery_hold", "attempt_id": attempt.attempt_id,
                                        "hold_reason": reason})
        # A maintenance worker only reads upstream quota. Once the instance
        # lock proves its exit, no uncertain external write needs protection.
        with ledger._transaction(write=True) as db:
            counts["maintenance_released"] = db.execute(
                "DELETE FROM reservations WHERE maintenance_claimed_at IS NOT NULL"
            ).rowcount
        yield RecoverySummary(**counts)
