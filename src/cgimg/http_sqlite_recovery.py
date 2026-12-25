"""Recover durable attempts before a replacement SQLite instance admits work."""
from contextlib import contextmanager, suppress
from dataclasses import dataclass
import time

from cgimg import http_managed_usage as usage
from cgimg.http_event_log import retain_image_event
from cgimg.http_managed_schema import M, timestamp
from cgimg.http_release import WriteDenied
from cgimg.http_settlement import settlement_event
from cgimg.http_sqlite_admin import apply_deferred_revoke
from cgimg.http_sqlite_generation import finish_generation, generation_status, pending_generations
from cgimg.http_sqlite_ledger import LedgerUnavailable
from cgimg.http_sqlite_schema import OPEN_ATTEMPT_TRIGGER, UNKNOWN_CLOSE_COLUMN
from cgimg.http_sqlite_usage import _bound_account, _write_account


@dataclass(frozen=True)
class RecoverySummary:
    not_sent: int
    rejected: int
    used: int
    pending: int
    maintenance_released: int = 0
    closed_unknown: int = 0


def close_unknown_generation(ledger, attempt, *, worker_exited, failure="worker_interrupted",
                             work=None, clock=time.time):
    """Close execution and require fresh quota proof without inventing a debit."""
    if worker_exited is not True:
        return False
    with ledger._transaction(write=True, settlement=True) as db:
        row = db.execute("""
            SELECT g.submit_intent_at, g.account_digest, g.deferred_command, g.deferred_command_digest,
                   g.closed_unknown_at
            FROM generation_attempts g
            WHERE (g.id, g.account_id, g.lease_id) = (?, ?, ?) AND g.managed = 1 AND g.outcome IS NULL
              AND g.submit_intent_at IS NOT NULL
              AND (g.refresh_intent_at IS NULL OR g.refresh_completed_at IS NOT NULL)
              AND NOT EXISTS (SELECT 1 FROM managed_generation_evidence e WHERE e.attempt_id = g.id)
        """, attempt._key()).fetchone()
        if row is None:
            return False
        intent, digest, command, fingerprint, closed = row
        if closed is not None:
            return True
        now = clock()
        if now < intent:
            return False
        account = _bound_account(db, attempt, digest)
        managed = account[M]
        usage.settle(managed, {"usage_pending": True, "possibly_submitted": True},
                     failure, ended_at=now, work=work, report_failure=False)
        if managed["state"] == "draining":
            managed.update(state="pending_validation", next_check_at=timestamp(now))
        elif managed["state"] == "quota_wait":
            managed["next_check_at"] = timestamp(now)
        _write_account(db, attempt, account)
        db.execute("""
            UPDATE generation_attempts SET closed_unknown_at = ?, deferred_command = NULL, deferred_command_digest = NULL
            WHERE (id, account_id, lease_id) = (?, ?, ?)
        """, (now, *attempt._key()))
        if command is not None:
            apply_deferred_revoke(db, attempt.account_id, command, fingerprint, now)
        deleted = db.execute("""
            DELETE FROM reservations WHERE (attempt_id, account_id, lease_id) = (?, ?, ?)
        """, attempt._key()).rowcount
        if deleted != 1:
            raise LedgerUnavailable("Generation reservation is missing")
    return True


def _confirmed_outcome(status):
    if status.evidence_conflicted or status.refresh_pending:
        return None
    if status.submit_intent_at is None:
        if status.confirmed_rejection_at is None and status.confirmed_debit_at is None:
            return "not_sent"
    elif status.confirmed_rejection_at is not None:
        return "rejected"
    elif status.confirmed_debit_at is not None:
        return "used"
    return None


def _finish_undelivered(ledger, attempt, status, outcome, clock):
    # There is no confirmation of parent delivery, even with a durable debit.
    failure = None
    if outcome == "used":
        failure = "lease_revoked" if status.submission_blocked else "worker_interrupted"
    return finish_generation(ledger, attempt, outcome, worker_exited=True, failure_code=failure, clock=clock)


def reconcile_exited_generation(ledger, attempt):
    """Retry only an owner-reported finalizer. Never infer exit from lease age."""
    status = generation_status(ledger, attempt)
    if status is None or status.closed_unknown_at is not None or status.delivered:
        return None
    outcome = _confirmed_outcome(status)
    if outcome and _finish_undelivered(ledger, attempt, status, outcome, time.time):
        return outcome
    return None


@contextmanager
def recover_sqlite_instance(ledger, *, clock=time.time):
    """Keep the instance lock active after recovery so new workers inherit it."""
    gate = ledger._write_gate
    if gate is None:
        raise LedgerUnavailable("SQLite worker recovery requires the release permit")

    # An orphaned worker retains the same open file description until exit.
    # The operator must preserve the instance lock inode across replacements.
    with gate.instance(require_existing=True), ledger.keep_wal_open():
        # Starting a new instance is never a continuation of an admitted request.
        if gate.snapshot()["mode"] != "running":
            raise WriteDenied("SQLite startup is frozen")
        # Additive for existing v12 ledgers. Older readers still see unknown
        # accounting and only discover in-flight work through reservations.
        with ledger._transaction(write=True) as db:
            if not db.execute("SELECT 1 FROM pragma_table_info('generation_attempts') "
                              "WHERE name = 'closed_unknown_at'").fetchone():
                db.execute(f"ALTER TABLE generation_attempts ADD COLUMN {UNKNOWN_CLOSE_COLUMN}")
                db.execute("DROP TRIGGER retain_open_attempt")
                db.execute(OPEN_ATTEMPT_TRIGGER)
        counts = {"not_sent": 0, "rejected": 0, "used": 0, "pending": 0, "closed_unknown": 0}
        for attempt in pending_generations(ledger):
            status = generation_status(ledger, attempt)
            if status is None or status.finished_at is not None or status.closed_unknown_at is not None:
                raise LedgerUnavailable("Pending SQLite generation is inconsistent")
            outcome = _confirmed_outcome(status)
            if outcome and _finish_undelivered(ledger, attempt, status, outcome, clock):
                counts[outcome] += 1
                settlement_event("image_worker_settlement_recovered", attempt, settlement=outcome)
            elif (outcome is None and not status.evidence_conflicted and not status.refresh_pending
                  and close_unknown_generation(ledger, attempt, worker_exited=True, clock=clock)):
                counts["closed_unknown"] += 1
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
