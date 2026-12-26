"""Apply managed commands or fence an active generation in the guarded ledger."""
from hashlib import sha256
import json
import time

from cgimg import http_inventory_sqlite as inventory
from cgimg.http_accounts import ID_FIELD, account_aliases
from cgimg.http_inventory import changes
from cgimg.http_managed_usage import advance
from cgimg.http_managed import (
    _apply_command, _candidate_credentials, _check_epoch, _digest, _is_command_replay,
)
from cgimg.http_managed_schema import M, ProtocolError, _binding_aliases, validate_command, validate_records
from cgimg.http_sqlite_ledger import LedgerUnavailable, _decode_account
from cgimg.http_sqlite_readonly import _held_alias_reasons, _query_view


def _lookup(db, source, account_id):
    saved = db.execute("SELECT id, payload FROM accounts WHERE source_instance = ? AND source_account_id = ?",
                       (source, account_id)).fetchone()
    if saved is None:
        return None, set()
    identifier, payload = saved
    account = _decode_account(payload, identifier)
    aliases = {alias for alias, in db.execute("SELECT alias FROM aliases WHERE account_id = ?", (identifier,))}
    if aliases != _binding_aliases(account):
        raise LedgerUnavailable("SQLite account aliases do not match account binding")
    return account, aliases


def _candidate_conflicts(db, aliases, identifier):
    for alias in aliases:
        if db.execute("SELECT 1 FROM aliases WHERE alias = ? AND account_id IS NOT ? LIMIT 1",
                      (alias, identifier)).fetchone():
            return True
    return False


def _defer_active_revoke(db, identifier, command, fingerprint):
    return db.execute("""
        UPDATE generation_attempts
        SET submission_blocked = 1, deferred_command = ?, deferred_command_digest = ?
        WHERE account_id = ? AND managed = 1 AND outcome IS NULL AND deferred_command IS NULL
          AND EXISTS (SELECT 1 FROM reservations AS r WHERE r.attempt_id = generation_attempts.id)
        RETURNING lease_id, submit_intent_at IS NOT NULL,
                  refresh_intent_at IS NOT NULL AND refresh_completed_at IS NULL
    """, (json.dumps(command, ensure_ascii=True, allow_nan=False), fingerprint, identifier)).fetchone()


def _apply_active_replacement(db, source, account_id, command, fingerprint, now, row):
    identifier = row[ID_FIELD]
    attempt = db.execute("""
        SELECT a.payload, g.id, g.account_digest, e.account_digest, e.kind
        FROM reservations AS r
        JOIN accounts AS a ON a.id = r.account_id
        JOIN generation_attempts AS g ON (g.id, g.account_id, g.lease_id) = (r.attempt_id, r.account_id, r.lease_id)
        LEFT JOIN managed_generation_evidence AS e ON e.attempt_id = g.id
        WHERE r.account_id = ? AND g.managed = 1 AND g.outcome IS NULL
          AND g.claimed_at <= ? AND g.expires_at > ?
          AND g.submission_blocked = 0 AND g.deferred_command IS NULL AND coalesce(e.conflicted, 0) = 0
    """, (identifier, now, now)).fetchone()
    if attempt is None:
        return None
    original, attempt_id, generation_digest, evidence_digest, evidence_kind = attempt
    if sha256(original.encode()).hexdigest() != (evidence_digest or generation_digest):
        raise LedgerUnavailable("Account changed during generation")
    candidate = account_aliases(_candidate_credentials(command))
    if _candidate_conflicts(db, candidate, identifier):
        raise ProtocolError(409, "binding_conflict")
    previous_observation = row[M]["observation"]
    updated, _ = _apply_command(source, account_id, row, command, fingerprint, now)
    managed = updated[M]
    managed["state"] = "draining"
    if evidence_kind == "rejected":
        # The old attempt still needs this evidence during settlement.
        managed["observation"] = previous_observation
    # Draining can hide a quota proof. Apply its revision before hashing so the
    # inventory flush cannot rewrite the payload under the in-flight attempt.
    if changes(json.loads(original), updated)[2]:
        advance(managed)
    validate_records([updated])
    payload = json.dumps(updated, ensure_ascii=True, allow_nan=False)
    digest = sha256(payload.encode()).hexdigest()
    db.execute("UPDATE accounts SET payload = ? WHERE id = ?", (payload, identifier))
    if evidence_digest is None:
        db.execute("UPDATE generation_attempts SET account_digest = ? WHERE id = ?", (digest, attempt_id))
    else:
        db.execute("UPDATE managed_generation_evidence SET account_digest = ? WHERE attempt_id = ?",
                   (digest, attempt_id))
    return True


def _apply(db, source, account_id, command, fingerprint, now, row, original_aliases):
    identifier = row[ID_FIELD] if row else None
    if command["desired_state"] == "active":
        candidate = account_aliases(_candidate_credentials(command))
        if _candidate_conflicts(db, candidate, identifier):
            raise ProtocolError(409, "binding_conflict")
    updated, _ = _apply_command(source, account_id, row, command, fingerprint, now)
    validate_records([updated])
    payload = json.dumps(updated, ensure_ascii=True, allow_nan=False)
    if identifier is None:
        db.execute("INSERT INTO accounts (payload) VALUES (?)", (payload,))
    else:
        db.execute("UPDATE accounts SET payload = ? WHERE id = ?", (payload, identifier))
    updated_aliases = _binding_aliases(updated)
    db.executemany("DELETE FROM aliases WHERE account_id = ? AND alias = ?",
                   ((updated[ID_FIELD], alias) for alias in original_aliases - updated_aliases))
    db.executemany("INSERT INTO aliases (account_id, alias) VALUES (?, ?)",
                   ((updated[ID_FIELD], alias) for alias in updated_aliases - original_aliases))


def apply_deferred_revoke(db, identifier, payload, fingerprint, now):
    """Apply validated management intent to an account after settling its attempt."""
    previous = db.execute("SELECT source_instance, source_account_id FROM accounts WHERE id = ?",
                          (identifier,)).fetchone()
    if previous is None or previous[0] is None:
        raise LedgerUnavailable("Deferred command has no managed account")
    source, account_id = previous
    row, aliases = _lookup(db, source, account_id)
    try:
        command = validate_command(json.loads(payload))
        if command["desired_state"] not in {"paused", "removed"}:
            raise ValueError
        if _is_command_replay(row, command, fingerprint):
            return
    except ValueError:
        raise LedgerUnavailable("Deferred management command is invalid") from None
    _apply(db, source, account_id, command, fingerprint, now, row, aliases)


def receive(ledger, source, account_id, command, key, cancel=None, *, clock=time.time, envelope=False):
    """Use the management HTTP command contract with an explicit SQLite ledger."""
    validate_command(command)
    fingerprint = _digest(source, account_id, command, key)
    fence = None
    with ledger._transaction(write=True) as db:
        now = clock()
        row, original_aliases = _lookup(db, source, account_id)
        identifier = row[ID_FIELD] if row else None
        held = _held_alias_reasons(db, (identifier,)) if identifier else {}
        if command.get("expected_inventory_epoch") is not None:
            try:
                version, _ = inventory.view(db, source, now)
            except ValueError:
                raise LedgerUnavailable("SQLite managed inventory unavailable") from None
            _check_epoch(command, version["inventory_revision"])
        if _is_command_replay(row, command, fingerprint):
            status = 200
        elif not identifier or not (held or db.execute(
                "SELECT 1 FROM reservations WHERE account_id = ?", (identifier,)).fetchone()):
            _apply(db, source, account_id, command, fingerprint, now, row, original_aliases)
            status = 202
        elif command["desired_state"] == "active":
            if not _apply_active_replacement(db, source, account_id, command, fingerprint, now, row):
                raise ProtocolError(503, "account_store_unavailable")
            status = 202
        else:
            status = None
            # Keep the first revoke with its attempt until settlement can apply it atomically.
            fence = _defer_active_revoke(db, identifier, command, fingerprint)
        if status is not None:
            db.flush_inventory()
            result = _query_view(db, source, now, account_id)
            return status, result if envelope else result["row"]
    if cancel is not None and fence is not None:
        lease_id, submitted, refreshing = fence
        if not submitted and not refreshing:
            cancel(identifier, lease_id)
    raise ProtocolError(503, "account_store_unavailable")
