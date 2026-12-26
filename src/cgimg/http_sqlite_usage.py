"""Persist upstream evidence and settle image use in the isolated ledger."""
from hashlib import sha256
import json
from uuid import uuid4

from cgimg import http_managed_usage as usage
from cgimg.http_managed_lease import Work
from cgimg.http_managed_outcome import UpstreamIssue, _observe, _zero_balance_check
from cgimg.http_managed_schema import M, _epoch, timestamp
from cgimg.http_quota_freshness import active_binding, expired_cycle_at, quota_checked_at
from cgimg.http_sqlite_ledger import LedgerUnavailable, _decode_account


def _bound_account(db, attempt, digest):
    row = db.execute("SELECT payload FROM accounts WHERE id = ?", (attempt.account_id,)).fetchone()
    if row is None or sha256(row[0].encode()).hexdigest() != digest:
        raise LedgerUnavailable("Account changed during generation")
    return _decode_account(row[0], attempt.account_id)


def _write_account(db, attempt, account):
    if M in account:
        usage.receipt(account[M])
    payload = json.dumps(account, ensure_ascii=True, allow_nan=False)
    db.execute("UPDATE accounts SET payload = ? WHERE id = ?", (payload, attempt.account_id))
    return sha256(payload.encode()).hexdigest()


def _reject_upload_token(db, attempt, digest, now):
    account = _bound_account(db, attempt, digest)
    managed = account.get(M)
    if not managed or not active_binding(managed):
        return False
    work = Work(attempt.account_id, attempt.lease_id, managed["active_revision"],
                managed["credential_revision"], "generate", managed["accepted_revision"], managed["operation_id"])
    issue = UpstreamIssue("auth_invalid", "generate", "web_generation", "token_revoked", 401)
    _observe(managed, work, issue, managed["web_user_id"], now=now)
    managed.update(state="reauth_required", next_check_at=None)
    _write_account(db, attempt, account)
    return True


def _finish_unsubmitted_drain(db, attempt, digest):
    if db.execute("""
        SELECT 1 FROM accounts WHERE id = ? AND json_extract(payload, '$._cgimg_managed.state') = 'draining'
    """, (attempt.account_id,)).fetchone():
        account = _bound_account(db, attempt, digest)
        account[M]["state"] = "pending_validation"
        _write_account(db, attempt, account)


def _record_evidence(db, attempt, now, *, kind="used", retry_after=None):
    selected = db.execute("""
        SELECT a.account_digest, a.submit_intent_at, a.expires_at, a.outcome, a.managed, e.kind, e.conflicted,
               EXISTS (SELECT 1 FROM reservations WHERE attempt_id = a.id)
        FROM generation_attempts AS a
        LEFT JOIN managed_generation_evidence AS e ON e.attempt_id = a.id
        WHERE a.id = ? AND a.account_id = ? AND a.lease_id = ?
    """, attempt._key()).fetchone()
    if selected is None:
        return False
    digest, intent, expires, outcome, managed_attempt, recorded, conflicted, reserved = selected
    if recorded == kind:
        return not conflicted
    if intent is None or not intent <= now < expires or outcome is not None or not reserved or conflicted:
        return False
    if recorded is not None:
        db.execute("UPDATE managed_generation_evidence SET conflicted = 1 WHERE attempt_id = ?",
                   (attempt.attempt_id,))
        return False
    account = _bound_account(db, attempt, digest)
    quota = {}
    if managed_attempt:
        if kind == "used":
            _apply_debit(account[M], quota, intent, now)
        else:
            _apply_rejection(account[M], retry_after, now)
        digest = _write_account(db, attempt, account)
    db.execute("""
        INSERT INTO managed_generation_evidence (attempt_id, kind, confirmed_at, account_digest, cycle, slot)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (attempt.attempt_id, kind, now, digest, quota.get("usage_cycle"), quota.get("usage_slot")))
    return True


def _apply_debit(managed, quota, intent, now):
    usage.set_quota_slot(managed, quota, intent)
    usage.advance(managed)
    if (expired_cycle_at(managed, now) is not None
            or (managed["quota_remaining"] is not None and not quota.get("usage_cycle"))):
        usage.require_quota_recheck(managed, now)
    elif managed["quota_remaining"] is not None:
        managed["quota_remaining"] = max(managed["quota_remaining"] - 1, 0)
        if managed["quota_remaining"] == 0 and managed["state"] != "draining":
            managed["state"] = "quota_wait"
            managed["next_check_at"] = timestamp(_zero_balance_check(now, managed["quota_reset_at"]))


def _apply_rejection(managed, retry_after, now):
    # Quota rejection changes the inventory usage view. Advance it before
    # hashing the payload so the inventory flush keeps that evidence digest.
    usage.advance(managed)
    checked = timestamp(now, timespec="microseconds")
    if quota_checked_at(managed):
        managed["quota_observation_at"] = checked
    reset_delay = _epoch(managed["quota_reset_at"]) - now
    delay = max(retry_after or 0, reset_delay, 60) if retry_after or reset_delay > 0 else 3600
    if managed["state"] != "draining":
        managed["state"] = "quota_wait"
    managed.update(quota_remaining=0, checked_at=checked,
                   next_check_at=timestamp(now + delay), failures=min(managed.get("failures", 0) + 1, 8),
                   observation={"id": str(uuid4()), "kind": "rate_limit", "stage": "generate",
                                "source_endpoint": "web_generation", "observed_web_user_id": managed["web_user_id"],
                                "http_status": 429, "code": "quota_exhausted",
                                "managed_revision": managed["active_revision"],
                                "credential_revision": managed["credential_revision"], "checked_at": checked})
    managed.pop("quota_mode", None)
    managed.pop("image_quota_unreported", None)
    managed.pop("usage_balance_uncertain", None)


def _settle_evidence(db, attempt, outcome, delivered, failure_code, now, *, work=None):
    if outcome == "used" and not delivered and failure_code is None:
        return False
    selected = db.execute("""
        SELECT confirmed_at, account_digest, cycle, slot FROM managed_generation_evidence
        WHERE attempt_id = ? AND kind = ? AND conflicted = 0
    """, (attempt.attempt_id, outcome)).fetchone()
    if selected is None:
        return False
    confirmed, digest, cycle, slot = selected
    if now < confirmed:
        return False
    account = _bound_account(db, attempt, digest)
    if M not in account:
        return True
    lease = {"usage_pending": True, "usage_cycle": cycle}
    if slot is not None:
        lease["usage_slot"] = slot
    if outcome == "rejected":
        observation = account[M]["observation"]
        lease.update(submit_rejected=True, usage_error={key: observation[key]
                     for key in ("code", "stage", "http_status")})
        failure_code = observation["code"]
    elif failure_code is not None:
        lease["usage_debited"] = True
    usage.settle(account[M], lease, failure_code, ended_at=now, work=work, report_failure=False)
    if account[M]["state"] == "draining":
        account[M]["state"] = "pending_validation"
    _write_account(db, attempt, account)
    return True
