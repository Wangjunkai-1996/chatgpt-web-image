"""Claim and resolve isolated SQLite maintenance leases."""
from dataclasses import dataclass
from hashlib import sha256
import json
from math import isfinite
import time
from uuid import uuid4

from cgimg import http_managed_usage as usage
from cgimg.http_accounts import account_aliases
from cgimg.http_managed_schema import M, _binding_aliases, _epoch, nonblank, validate_records
from cgimg.http_quota_freshness import MAINTENANCE_PRIORITY, active_binding, maintenance_due, quota_block_reason
from cgimg.http_sqlite_ledger import LedgerUnavailable, _Occupied, _decode_account, _reserve_aliases


@dataclass(frozen=True)
class MaintenanceLease:
    account_id: str
    lease_id: str


def _validating(managed):
    return (managed["state"] in {"pending_validation", "draining"}
            and managed["desired_state"] == "active" and not managed["terminal_blocked"])


def _pending_aliases(managed):
    pending = managed["pending"]
    return account_aliases({**pending, "email": pending["expected_email"]})


def _other_owner(db, table, aliases, account_id):
    # Both callers supply a fixed table name from the ledger schema.
    return any(db.execute(f"SELECT 1 FROM {table} WHERE alias = ? AND account_id != ? LIMIT 1",
                          (alias, account_id)).fetchone() for alias in aliases)


def _binding(db, account_id, account, *, held=False):
    aliases = _binding_aliases(account)
    persisted = {alias for alias, in db.execute("SELECT alias FROM aliases WHERE account_id = ?", (account_id,))}
    if aliases != persisted:
        raise LedgerUnavailable("SQLite maintenance aliases do not match the account binding")
    if held:
        if _validating(account[M]):
            aliases |= _pending_aliases(account[M])
        locked = {alias for alias, in db.execute("SELECT alias FROM held_aliases WHERE account_id = ?", (account_id,))}
        if aliases != locked:
            raise LedgerUnavailable("SQLite maintenance aliases do not match the reservation")
    return aliases


def _priority(account, now):
    managed = account[M]
    if _validating(managed):
        if _epoch(managed["next_check_at"]) <= now:
            return (0, _epoch(managed["next_check_at"] or managed.get("validation_requested_at")))
        return None
    if not active_binding(managed):
        return None
    due = maintenance_due(account, now)
    if due > now:
        return None
    if not nonblank(managed.get("email")):
        raise LedgerUnavailable("SQLite quota recheck has no verified email")
    return (1, due - (MAINTENANCE_PRIORITY if quota_block_reason(account, now) else 0))


def _candidate(ledger, clock):
    with ledger._transaction() as db:
        now = clock()
        best = None
        for account_id, payload in db.execute("""
            SELECT id, payload FROM accounts AS a
            WHERE source_instance IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM reservations WHERE account_id = a.id)
              AND NOT EXISTS (SELECT 1 FROM aliases JOIN held_aliases USING (alias) WHERE aliases.account_id = a.id)
            ORDER BY ordinal
        """):
            account = _decode_account(payload, account_id)
            priority = _priority(account, now)
            if priority is not None and (best is None or priority < best[0]):
                if priority[0] == 0 and _other_owner(db, "held_aliases", _pending_aliases(account[M]), account_id):
                    continue
                best = (priority, account_id, sha256(payload.encode()).hexdigest())
    return best


def _write_account(db, account_id, account):
    validate_records([account])
    payload = json.dumps(account, ensure_ascii=True, allow_nan=False)
    db.execute("UPDATE accounts SET payload = ? WHERE id = ?", (payload, account_id))
    return payload


def claim_quota_recheck(ledger, *, duration=240, clock=time.time):
    """Select due maintenance outside the writer and claim its exact version."""
    if type(duration) not in (int, float) or not isfinite(duration) or duration <= 0:
        raise ValueError("Invalid SQLite quota recheck duration")
    selected = _candidate(ledger, clock)
    if selected is None:
        return None
    _, account_id, fingerprint = selected
    work = MaintenanceLease(account_id, uuid4().hex)
    try:
        with ledger._transaction(write=True) as db:
            now = clock()
            current = db.execute("SELECT payload FROM accounts WHERE id = ?", (account_id,)).fetchone()
            if current is None or sha256(current[0].encode()).hexdigest() != fingerprint:
                return None
            payload, = current
            account = _decode_account(payload, account_id)
            if _priority(account, now) is None:
                return None
            aliases = _binding(db, account_id, account)
            managed = account[M]
            pending = _pending_aliases(managed) if _validating(managed) else set()
            if _other_owner(db, "held_aliases", pending, account_id):
                return None
            _reserve_aliases(db, account_id, work.lease_id)
            if pending:
                db.executemany("INSERT INTO held_aliases (alias, account_id) VALUES (?, ?)",
                               ((alias, account_id) for alias in pending - aliases))
                if managed["state"] == "draining":
                    managed["state"] = "pending_validation"
                    payload = _write_account(db, account_id, account)
            elif managed["state"] == "ready" and usage.needs_quota_recheck(account, now):
                usage.require_quota_recheck(managed, now)
                usage.advance(managed)
                payload = _write_account(db, account_id, account)
            db.execute("""
                UPDATE reservations SET maintenance_claimed_at = ?, maintenance_expires_at = ?,
                    maintenance_account_digest = ?
                WHERE account_id = ? AND lease_id = ?
            """, (now, now + duration, sha256(payload.encode()).hexdigest(), account_id, work.lease_id))
    except _Occupied:
        return None
    return work


def _current(db, work, now):
    selected = db.execute("""
        SELECT a.payload, r.maintenance_account_digest, r.maintenance_expires_at
        FROM reservations AS r JOIN accounts AS a ON a.id = r.account_id
        WHERE r.account_id = ? AND r.lease_id = ?
          AND r.maintenance_claimed_at <= ? AND r.maintenance_expires_at > ?
    """, (work.account_id, work.lease_id, now, now)).fetchone()
    if selected is None:
        return None
    payload, fingerprint, expires_at = selected
    if sha256(payload.encode()).hexdigest() != fingerprint:
        raise LedgerUnavailable("SQLite quota recheck account changed")
    account = _decode_account(payload, work.account_id)
    if not (_validating(account[M]) or active_binding(account[M])):
        raise LedgerUnavailable("SQLite quota recheck account is unavailable")
    _binding(db, work.account_id, account, held=True)
    return account, expires_at


def read_quota_recheck(ledger, work, *, clock=time.time):
    """Resolve the exact credential and expected identity before taking an external proof."""
    with ledger._transaction() as db:
        current = _current(db, work, clock())
        if current is None:
            return None
        account, expires_at = current
    if clock() >= expires_at:
        return None
    managed = account[M]
    pending = managed.get("pending")
    expected_identity = {"user_id": managed["web_user_id"], "workspace_id": managed["workspace_id"],
                         "email": pending["expected_email"] if pending else managed["email"]}
    credential = pending if pending else account
    return credential["access_token"], expected_identity, expires_at
