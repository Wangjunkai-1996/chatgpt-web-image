"""Apply last-image quota evidence to the exact SQLite generation attempt."""
import time

from cgimg.http_account_proof import Proof
from cgimg.http_managed_outcome import UpstreamIssue, _quota, _same_binding
from cgimg.http_managed_schema import M, nonblank, safe_int
from cgimg.http_sqlite_generation import _timestamp
from cgimg.http_sqlite_ledger import LedgerUnavailable
from cgimg.http_sqlite_usage import _bound_account, _write_account


def _current_account(db, attempt, now):
    selected = db.execute("""
        SELECT account_digest, preflight_completed_at FROM generation_attempts
        WHERE id = ? AND account_id = ? AND lease_id = ?
          AND claimed_at <= ? AND expires_at > ? AND outcome IS NULL
          AND submit_intent_at IS NULL AND submission_blocked = 0
          AND (refresh_intent_at IS NULL OR refresh_completed_at <= ?)
          AND EXISTS (SELECT 1 FROM reservations WHERE attempt_id = generation_attempts.id)
    """, (*attempt._key(), now, now, now)).fetchone()
    if selected is None:
        raise LedgerUnavailable("Last-image quota check is no longer current")
    digest, completed = selected
    account = _bound_account(db, attempt, digest)
    managed = account.get(M, {})
    if completed is None and managed.get("quota_remaining") == 1:
        if managed["state"] == "draining":
            raise LedgerUnavailable("Last-image quota check is no longer current")
        return account
    return None


def last_image_identity(ledger, attempt, *, clock=time.time):
    """Return the bound identity only if the worker needs a fresh proof."""
    with ledger._transaction() as db:
        account = _current_account(db, attempt, _timestamp(clock()))
    if account is None:
        return None
    managed = account[M]
    return {"user_id": managed["web_user_id"], "workspace_id": managed["workspace_id"], "email": managed["email"]}


def complete_last_image_preflight(ledger, attempt, proof, *, clock=time.time):
    """Persist validated quota evidence and its attempt binding in one transaction."""
    if (not isinstance(proof, Proof) or not all(nonblank(value) for value in
            (proof.user_id, proof.workspace_id, proof.email))
            or (proof.remaining is None and (proof.reset is not None or proof.total is not None))
            or (proof.remaining is not None and not safe_int(proof.remaining))
            or (proof.total is not None and not safe_int(proof.total, proof.remaining))
            or (proof.reset is not None and not nonblank(proof.reset))):
        raise ValueError("Invalid last-image quota proof")
    with ledger._transaction(write=True) as db:
        now = _timestamp(clock())
        account = _current_account(db, attempt, now)
        if account is None:
            return False
        managed = account[M]
        if not _same_binding(managed, proof):
            raise UpstreamIssue("identity_conflict", "identity", "local_validation", "identity_mismatch")
        managed["observation"] = None
        _quota(managed, proof.remaining, proof.reset, proof.total, now=now)
        digest = _write_account(db, attempt, account)
        db.execute("""
            UPDATE generation_attempts SET account_digest = ?, preflight_completed_at = ?
            WHERE id = ? AND account_id = ? AND lease_id = ?
        """, (digest, now, *attempt._key()))
    return True
