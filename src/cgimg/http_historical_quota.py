"""Reconcile one imported historical hold using the current binding's quota proof."""
import argparse
import json
import time

from cgimg.http_account_proof import Proof
from cgimg.http_managed_outcome import UpstreamIssue, _quota, _same_binding
from cgimg.http_managed_schema import M, _binding_aliases, _epoch, nonblank, safe_int, timestamp
from cgimg.http_sqlite_ledger import LedgerIdentity, LedgerUnavailable, SqliteLedger, _decode_account
from cgimg.http_sqlite_maintenance_lease import _write_account
from cgimg.http_sqlite_maintenance_proof import inspect_quota
from cgimg.http_sqlite_schema import HISTORICAL_HOLD_UPDATE_GUARD

RECEIPT = "_cgimg_historical_quota_reconciliation"


def _read(db, source, account_id):
    return db.execute("""
        SELECT a.id, a.payload, r.lease_id, r.historical_seq, r.attempt_id, r.maintenance_claimed_at
        FROM accounts a LEFT JOIN reservations r ON r.account_id = a.id
        WHERE a.source_instance = ? AND a.source_account_id = ?
    """, (source, account_id)).fetchone()


def reconcile_historical_quota(ledger, source, account_id, expected_seq, *, inspect=inspect_quota, clock=time.time):
    """Keep the migration hold until a newer numeric quota cycle is committed."""
    if not nonblank(source) or not safe_int(account_id, 1) or not safe_int(expected_seq, 1):
        raise ValueError("Invalid historical quota binding or sequence")
    with ledger._transaction() as db:
        original = _read(db, source, account_id)
        if original is None:
            return "hold_missing"
        local_id, payload, lease, seq, attempt, maintenance = original
        account = _decode_account(payload, local_id)
        if seq != expected_seq:
            receipt = account.get(RECEIPT, {})
            return "already_reconciled" if seq is None and receipt.get("seq") == expected_seq else "hold_changed"
        managed = account[M]
        desired = managed["desired_state"]
        if (attempt is not None or maintenance is not None or not managed.get("usage_balance_uncertain")
                or managed["terminal_blocked"] or managed.get("pending")
                or managed["accepted_revision"] != managed["active_revision"]
                or (desired, managed["state"]) not in {("active", "quota_wait"), ("active", "ready"), ("paused", "paused")}):
            return "hold_not_settled"
        if db.execute("""SELECT 1 FROM generation_attempts WHERE account_id=? AND outcome IS NULL
                      AND closed_unknown_at IS NULL LIMIT 1""", (local_id,)).fetchone():
            return "generation_pending"
        aliases = {alias for alias, in db.execute("SELECT alias FROM held_aliases WHERE account_id=?", (local_id,))}
        if not aliases or aliases != _binding_aliases(account):
            return "hold_identity_changed"
        previous_reset = _epoch(managed["quota_reset_at"])
        event = next((e for e in managed.get("recent_usage", ()) if e.get("seq") == expected_seq), None)
        if not event or event.get("outcome") != "failure" or event.get("charge") != "unknown":
            return "hold_evidence_missing"
        if not previous_reset or previous_reset > clock() or _epoch(event["at"]) >= previous_reset:
            return "new_cycle_unconfirmed"
        expected = {"user_id": managed["web_user_id"], "email": managed["email"], "workspace_id": managed["workspace_id"]}
        access_token = account.get("access_token")
        if not nonblank(access_token) or not all(nonblank(value) for value in expected.values()):
            return "hold_identity_missing"
    deadline = time.monotonic() + 20
    try:
        proof = inspect(access_token, expected, deadline)
    except UpstreamIssue as issue:
        return issue.code
    except TimeoutError:
        return "proof_timeout"
    if time.monotonic() >= deadline:
        return "proof_timeout"
    if (not isinstance(proof, Proof) or not all(nonblank(v) for v in (proof.user_id, proof.email, proof.workspace_id))
            or not _same_binding(managed, proof)):
        return "proof_identity_mismatch"
    if not safe_int(proof.remaining) or proof.total is not None and not safe_int(proof.total, proof.remaining):
        return "numeric_quota_unconfirmed"
    with ledger._transaction(write=True) as db:
        now = clock()
        if _epoch(proof.reset) <= max(now, previous_reset):
            return "new_cycle_unconfirmed"
        current = _read(db, source, account_id)
        if current != original:
            if current is not None and current[3] is None:
                saved = _decode_account(current[1], local_id).get(RECEIPT, {})
                if (saved.get("seq"), saved.get("lease_id")) == (seq, lease):
                    return "already_reconciled"
            return "hold_changed"
        if ({alias for alias, in db.execute("SELECT alias FROM held_aliases WHERE account_id=?", (local_id,))} != aliases
                or db.execute("""SELECT 1 FROM generation_attempts WHERE account_id=? AND outcome IS NULL
                              AND closed_unknown_at IS NULL LIMIT 1""", (local_id,)).fetchone()):
            return "hold_changed"
        original_event = dict(event)
        account[RECEIPT] = {"seq": seq, "lease_id": lease, "result": "superseded_unconfirmed",
                            "historical_usage": original_event, "reconciled_at": timestamp(now),
                            "previous_reset_at": managed["quota_reset_at"], "quota_remaining": proof.remaining,
                            "quota_reset_at": proof.reset, "managed_revision": managed["accepted_revision"],
                            "credential_revision": managed["credential_revision"]}
        _quota(managed, proof.remaining, proof.reset, proof.total, now=now)
        if desired == "paused":
            managed.update(state="paused", next_check_at=None)
        _write_account(db, local_id, account)
        db.execute(HISTORICAL_HOLD_UPDATE_GUARD)
        if db.execute("""UPDATE reservations SET historical_seq=NULL WHERE account_id=? AND lease_id=?
                      AND historical_seq=?""", (local_id, lease, seq)).rowcount != 1:
            raise LedgerUnavailable("Historical quota reservation changed")
        if db.execute("DELETE FROM reservations WHERE account_id=? AND lease_id=?",
                      (local_id, lease)).rowcount != 1:
            raise LedgerUnavailable("Historical quota reservation could not be closed")
        db.flush_inventory()
    return "reconciled"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory")
    parser.add_argument("--ledger-id", required=True)
    parser.add_argument("--batch", required=True)
    parser.add_argument("--permit", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--account-id", required=True, type=int)
    parser.add_argument("--historical-seq", required=True, type=int)
    args = parser.parse_args(argv)
    ledger = SqliteLedger.open_guarded(args.directory, LedgerIdentity(args.ledger_id, args.batch), args.permit)
    outcome = reconcile_historical_quota(ledger, args.source, args.account_id, args.historical_seq)
    print(json.dumps({"account_id": args.account_id, "historical_seq": args.historical_seq, "result": outcome}))
    return int(outcome not in {"reconciled", "already_reconciled"})


if __name__ == "__main__":
    raise SystemExit(main())
