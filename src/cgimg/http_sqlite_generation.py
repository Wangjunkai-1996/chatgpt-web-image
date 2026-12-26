"""Durable generation attempts for the isolated SQLite ledger."""
from dataclasses import dataclass
import time
from uuid import uuid4

from cgimg.http_account_lock_timing import measure_pool_timing
from cgimg.http_capacity import RequestDeadlineExceeded
from cgimg.http_image_evidence import LOCAL_CODES
from cgimg.http_managed_outcome import UpstreamIssue
from cgimg.http_sqlite_admin import apply_deferred_revoke
from cgimg.http_sqlite_candidates import eligible_account_digest
from cgimg.http_sqlite_ledger import LedgerBusy, LedgerUnavailable, _Occupied, _reserve_aliases
from cgimg.http_sqlite_usage import (
    _finish_unsubmitted_drain, _record_evidence, _reject_upload_token, _settle_evidence,
)


@dataclass(frozen=True)
class GenerationAttempt:
    attempt_id: str
    account_id: str
    lease_id: str

    def _key(self):
        return self.attempt_id, self.account_id, self.lease_id


@dataclass(frozen=True)
class GenerationStatus:
    expires_at: float
    submit_intent_at: float | None
    submission_blocked: bool
    outcome: str | None
    delivered: bool | None
    finished_at: float | None
    confirmed_debit_at: float | None
    confirmed_rejection_at: float | None
    evidence_conflicted: bool
    failure_code: str | None
    refresh_pending: bool
    closed_unknown_at: float | None


def _timestamp(value):
    if type(value) not in (float, int) or not 0 <= value < float("inf"):
        raise ValueError("Invalid generation timestamp")
    return value


def claim_generation(ledger, account_id, expires_at, *, expected_aliases=None, monotonic_deadline=None,
                     clock=time.time, monotonic=time.monotonic):
    def check_budget():
        if monotonic_deadline is not None and monotonic() >= monotonic_deadline:
            raise RequestDeadlineExceeded("SQLite generation claim deadline expired")

    expires_at = _timestamp(expires_at)
    attempt = GenerationAttempt(uuid4().hex, account_id, uuid4().hex)
    check_budget()
    try:
        with measure_pool_timing("sqlite_claim_generation", busy_error=LedgerBusy), ledger._transaction(write=True) as db:
            now = _timestamp(clock())
            if expires_at <= now:
                return None
            account = eligible_account_digest(db, account_id, now, expected_aliases)
            if account is None:
                return None
            digest, _ = account
            check_budget()
            db.execute("""
                INSERT INTO generation_attempts (id, account_id, lease_id, claimed_at, expires_at, account_digest, managed)
                SELECT ?, id, ?, ?, ?, ?, source_instance IS NOT NULL FROM accounts WHERE id = ?
            """, (attempt.attempt_id, attempt.lease_id, now, expires_at, digest, account_id))
            _reserve_aliases(db, account_id, attempt.lease_id, attempt.attempt_id)
            check_budget()
    except _Occupied:
        return None
    return attempt


def generation_status(ledger, attempt):
    with measure_pool_timing("sqlite_generation_status", busy_error=LedgerBusy), ledger._transaction() as db:
        row = db.execute("""
            SELECT a.expires_at, a.submit_intent_at, a.submission_blocked, a.outcome, a.delivered, a.finished_at,
                   e.confirmed_at, e.kind, e.conflicted, a.failure_code,
                   a.refresh_intent_at IS NOT NULL AND a.refresh_completed_at IS NULL, a.closed_unknown_at
            FROM generation_attempts AS a
            LEFT JOIN managed_generation_evidence AS e ON e.attempt_id = a.id
            WHERE a.id = ? AND a.account_id = ? AND a.lease_id = ?
        """, attempt._key()).fetchone()
    if row is None:
        return None
    expires, intent, blocked, outcome, delivered, finished, confirmed, kind, conflicted, failure, refresh_pending, closed_unknown_at = row
    return GenerationStatus(expires, intent, bool(blocked), outcome,
                            None if delivered is None else bool(delivered), finished,
                            confirmed if kind == "used" else None, confirmed if kind == "rejected" else None,
                            bool(conflicted), failure, bool(refresh_pending), closed_unknown_at)


def pending_generations(ledger):
    """Find persisted work after the original caller has exited."""
    with ledger._transaction() as db:
        rows = db.execute("""
            SELECT attempt_id, account_id, lease_id FROM reservations
            WHERE attempt_id IS NOT NULL ORDER BY attempt_id
        """).fetchall()
    return [GenerationAttempt(*row) for row in rows]


def record_submit_intent(ledger, attempt, *, expected_access_token=None, clock=time.time):
    """Only an affirmative result from the original call grants permission to send."""
    with measure_pool_timing("sqlite_submit_intent", busy_error=LedgerBusy), ledger._transaction(write=True) as db:
        now = _timestamp(clock())
        account = eligible_account_digest(db, attempt.account_id, now, expected_access_token=expected_access_token,
                                          owned_attempt=True)
        if account is None:
            return False
        digest, needs_preflight = account
        grant = db.execute("""
            UPDATE generation_attempts SET submit_intent_at = ?
            WHERE id = ? AND account_id = ? AND lease_id = ?
              AND account_digest = ? AND claimed_at <= ? AND expires_at > ?
              AND outcome IS NULL AND submit_intent_at IS NULL AND submission_blocked = 0
              AND (refresh_intent_at IS NULL OR refresh_completed_at <= ?)
              AND (preflight_completed_at <= ? OR (preflight_completed_at IS NULL AND NOT ?))
              AND EXISTS (SELECT 1 FROM reservations WHERE attempt_id = generation_attempts.id)
            RETURNING expires_at
        """, (now, *attempt._key(), digest, now, now, now, now, needs_preflight)).fetchone()
    return grant is not None and _timestamp(clock()) < grant[0]


def block_generation_submission(ledger, attempt):
    """Block future authorization while preserving the existing attempt and identity hold."""
    with ledger._transaction(write=True) as db:
        changed = db.execute("""
            UPDATE generation_attempts SET submission_blocked = 1
            WHERE id = ? AND account_id = ? AND lease_id = ? AND outcome IS NULL AND closed_unknown_at IS NULL AND submission_blocked = 0
        """, attempt._key()).rowcount
    return changed == 1


def record_generation_debit(ledger, attempt, *, clock=time.time):
    """Persist verified upstream use independently of parent-observed delivery."""
    with measure_pool_timing("sqlite_confirm_debit", busy_error=LedgerBusy), ledger._transaction(
            write=True, settlement=True) as db:
        return _record_evidence(db, attempt, _timestamp(clock()))


def record_generation_rejection(ledger, attempt, issue, *, rejected_submit=False, clock=time.time):
    """Persist explicit quota rejection established by the submission transport."""
    if (rejected_submit is not True or not isinstance(issue, UpstreamIssue)
            or type(issue.status) is not int
            or (issue.kind, issue.stage, issue.endpoint, issue.status, issue.code)
            != ("rate_limit", "generate", "web_generation", 429, "quota_exhausted")):
        return False
    retry_after = issue.delay
    if retry_after is not None and not (type(retry_after) is int and 60 <= retry_after <= 86400):
        return False
    with measure_pool_timing("sqlite_confirm_rejection", busy_error=LedgerBusy), ledger._transaction(write=True) as db:
        return _record_evidence(db, attempt, _timestamp(clock()), kind="rejected", retry_after=retry_after)


record_managed_debit = record_generation_debit
record_managed_rejection = record_generation_rejection


def finish_generation(ledger, attempt, outcome, *, worker_exited, delivered=False, failure_code=None,
                      work=None, clock=time.time):
    """Release after confirmed exit and result, including any parent-validated image."""
    if (type(delivered) is not bool or type(worker_exited) is not bool
            or outcome not in ("not_sent", "rejected", "used", None)
            or (delivered and outcome != "used")
            or (failure_code is not None and (outcome != "used" or delivered
                 or not isinstance(failure_code, str) or failure_code not in LOCAL_CODES))):
        raise ValueError("Invalid generation result")
    if not worker_exited or outcome is None:
        return False
    auth_rejected = False
    with measure_pool_timing("sqlite_finish_generation", busy_error=LedgerBusy), ledger._transaction(
            write=True, settlement=outcome != "not_sent") as db:
        now = _timestamp(clock())
        row = db.execute("""
            SELECT claimed_at, submit_intent_at, outcome, delivered, failure_code, submission_blocked,
                   refresh_intent_at, refresh_completed_at, deferred_command, deferred_command_digest, account_digest, closed_unknown_at
            FROM generation_attempts
            WHERE id = ? AND account_id = ? AND lease_id = ?
        """, attempt._key()).fetchone()
        if row is None:
            return False
        (claimed, intent, previous, previous_delivered, previous_failure, blocked, refresh, refreshed,
         deferred_command, deferred_fingerprint, account_digest, closed_unknown_at) = row
        if closed_unknown_at is not None:
            return False
        if previous is not None:
            return (previous, previous_delivered, previous_failure) == (outcome, delivered, failure_code)
        if ((intent is None) != (outcome == "not_sent") or (blocked and delivered)
                or (refresh is not None and refreshed is None)):
            return False
        if now < (intent if intent is not None else refreshed if refreshed is not None else claimed):
            return False
        if outcome == "not_sent":
            if not blocked and getattr(work, "upload_token_revoked", False):
                auth_rejected = _reject_upload_token(db, attempt, account_digest, now)
            if not auth_rejected:
                _finish_unsubmitted_drain(db, attempt, account_digest)
        elif not _settle_evidence(db, attempt, outcome, delivered, failure_code, now, work=work):
            return False
        db.execute("""
            UPDATE generation_attempts SET outcome = ?, delivered = ?, finished_at = ?, failure_code = ?,
                   deferred_command = NULL, deferred_command_digest = NULL
            WHERE id = ? AND account_id = ? AND lease_id = ?
        """, (outcome, delivered, now, failure_code, *attempt._key()))
        if deferred_command is not None:
            apply_deferred_revoke(db, attempt.account_id, deferred_command, deferred_fingerprint, now)
        deleted = db.execute("""
            DELETE FROM reservations WHERE attempt_id = ? AND account_id = ? AND lease_id = ?
        """, attempt._key()).rowcount
        if deleted != 1:
            raise LedgerUnavailable("Generation reservation is missing")
    # A failed commit must never grant a replacement.
    if auth_rejected:
        work.image_lease = "auth_rejected"
    return True
