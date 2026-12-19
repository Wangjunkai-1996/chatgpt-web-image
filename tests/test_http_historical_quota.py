"""Exercise the historical settlement against the real ledger and dispatch selector."""
from dataclasses import replace
import time
from uuid import uuid4

import pytest

from cgimg.http_account_proof import Proof
from cgimg.http_accounts import ID_FIELD
from cgimg.http_historical_quota import RECEIPT, reconcile_historical_quota
from cgimg.http_managed_schema import M, timestamp
from cgimg.http_sqlite_admin import receive
from cgimg.http_sqlite_candidates import select_generation_candidates
from cgimg.http_sqlite_ledger import LedgerUnavailable, _reserve_aliases
from tests.test_http_sqlite_usage import scenario


def _selected(ledger, now):
    return {row.account_id for row in select_generation_candidates(
        ledger, 20, deadline=time.monotonic() + 3, clock=lambda: now)}


def test_operator_pause_blocks_unreported_binding_in_selector(scenario):
    ledger, row, now = scenario
    identifier = row[ID_FIELD]
    row[M].update(account_id=4358, quota_remaining=None, quota_total=None,
                  quota_reset_at=None, quota_mode="unreported")
    ledger.insert_account(row)
    other = {ID_FIELD: "other", "access_token": "unrelated-fixture"}
    ledger.insert_account(other)
    assert _selected(ledger, now) == {identifier, "other"}
    command = {"expected_target_instance": "target", "operation_id": str(uuid4()), "managed_revision": 2,
               "desired_state": "paused", "reason": "operator_pause", "permanent": False}
    _, result = receive(ledger, "source", 4358, command, b"s" * 32)
    assert result["state"] == "paused"
    assert _selected(ledger, now) == {"other"}
    assert ledger.get_account(identifier)[M]["quota_remaining"] is None


def test_reconcile_ten_imported_holds(scenario):
    ledger, template, now = scenario
    rows = []
    for n in range(10):
        row = {**template}
        identifier = f"fixture-{n}"
        email = f"{identifier}@example.test"
        row.update({ID_FIELD: identifier, "email": email, "user_id": identifier,
                    "access_token": f"token-{n}", "refresh_token": f"refresh-{n}"})
        paused = n >= 8
        event = {"seq": 91, "at": timestamp(now - 300), "outcome": "failure", "charge": "unknown",
                 "stage": "poll", "code": "upstream_timeout"}
        row[M] = {**template[M], "account_id": n + 1, "web_user_id": identifier, "email": email,
                  "state": "paused" if paused else "quota_wait", "desired_state": "paused" if paused else "active",
                  "quota_reset_at": timestamp(now - 180), "next_check_at": None if paused else timestamp(now - 150),
                  "usage_balance_uncertain": True, "recent_usage": [event], "usage_revision": 91}
        ledger.insert_account(row)
        with ledger._transaction(write=True) as db:
            _reserve_aliases(db, identifier, f"lease-{n}", historical_seq=91)
        rows.append((identifier, email, event))

    assert not _selected(ledger, now)
    with pytest.raises(LedgerUnavailable), ledger._transaction(write=True) as db:
        db.execute("UPDATE reservations SET historical_seq=NULL WHERE account_id='fixture-0'")
    old = Proof("fixture-0", rows[0][1], "personal", 2, timestamp(now - 180), 5)
    call = lambda proof: reconcile_historical_quota(
        ledger, "source", 1, 91, inspect=lambda *_: proof, clock=lambda: now)
    assert call(old) == "new_cycle_unconfirmed"
    assert call(replace(old, remaining=None, total=None, reset=None)) == "numeric_quota_unconfirmed"
    assert call(replace(old, user_id="another-account")) == "proof_identity_mismatch"
    assert not _selected(ledger, now)

    with ledger._transaction(write=True) as db:
        db.execute("""CREATE TRIGGER test_atomic BEFORE DELETE ON reservations
                      WHEN OLD.account_id='fixture-0' BEGIN SELECT RAISE(ABORT, 'test'); END""")
    with pytest.raises(LedgerUnavailable):
        call(replace(old, reset=timestamp(now + 3600)))
    assert RECEIPT not in ledger.get_account("fixture-0")
    assert not _selected(ledger, now)
    with ledger._transaction(write=True) as db:
        db.execute("DROP TRIGGER test_atomic")

    for n, (identifier, email, event) in enumerate(rows):
        def read(token, expected, deadline):
            assert token == f"token-{n}" and expected["user_id"] == identifier
            return Proof(identifier, email, "personal", 0 if n == 7 else 2, timestamp(now + 3600), 5)

        def settle(reader):
            return reconcile_historical_quota(ledger, "source", n + 1, 91, inspect=reader, clock=lambda: now)

        assert settle(read) == "reconciled"
        assert settle(lambda *_: pytest.fail("replayed the upstream read")) == "already_reconciled"
        updated = ledger.get_account(identifier)
        assert updated[RECEIPT]["historical_usage"] == event
        assert updated[M]["recent_usage"] == [event] and updated[M]["successful_images_total"] == 70
        assert updated[M]["state"] == ("paused" if n >= 8 else "quota_wait" if n == 7 else "ready")
    with ledger._transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM reservations").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM held_aliases").fetchone() == (0,)
    assert _selected(ledger, now) == {f"fixture-{n}" for n in range(7)}


@pytest.mark.parametrize("paused", [False, True])
@pytest.mark.parametrize("unreported", [False, True])
def test_fresh_credential_reconciles_expired_hold_atomically(scenario, paused, unreported):
    ledger, row, now = scenario
    identifier = row[ID_FIELD]
    event = {"seq": 91, "at": timestamp(now - 300), "outcome": "failure", "charge": "unknown",
             "stage": "poll", "code": "upstream_timeout"}
    row[M].update(state="paused" if paused else "quota_wait", desired_state="paused" if paused else "active",
                  quota_reset_at=timestamp(now - 180), usage_balance_uncertain=True,
                  recent_usage=[event], usage_revision=91, next_check_at=None if paused else timestamp(now))
    ledger.insert_account(row)
    with ledger._transaction(write=True) as db:
        _reserve_aliases(db, identifier, "historical-lease", historical_seq=91)
    credentials = {"access_token": "replacement-access", "refresh_token": "replacement-refresh",
                   "expected_email": row[M]["email"]}
    proof = Proof(row[M]["web_user_id"], row[M]["email"], "personal",
                  None if unreported else 2, None if unreported else timestamp(now + 3600),
                  None if unreported else 5)

    def inspect(token, expected, deadline):
        assert token == credentials["access_token"]
        assert expected["user_id"] == proof.user_id and deadline > time.monotonic()
        return proof

    def reconcile(**kwargs):
        return reconcile_historical_quota(ledger, "source", 7, 91, inspect=inspect, clock=lambda: now,
                                          credentials=credentials, **kwargs)

    if unreported:
        assert reconcile() == "numeric_quota_unconfirmed"
        assert ledger.get_account(identifier) == row
    with ledger._transaction(write=True) as db:
        db.execute("""CREATE TRIGGER reject_historical_release BEFORE DELETE ON reservations
                      BEGIN SELECT RAISE(ABORT, 'synthetic rollback'); END""")
    with pytest.raises(LedgerUnavailable):
        reconcile(allow_unreported=True)
    assert ledger.get_account(identifier) == row
    with ledger._transaction(write=True) as db:
        db.execute("DROP TRIGGER reject_historical_release")
    assert reconcile(allow_unreported=True) == "reconciled"
    updated = ledger.get_account(identifier)
    managed = updated[M]
    assert updated["access_token"] == credentials["access_token"]
    assert updated["refresh_token"] == credentials["refresh_token"]
    assert managed["credential_revision"] == row[M]["credential_revision"] + 1
    assert managed["state"] == ("paused" if paused else "ready")
    assert managed["quota_remaining"] == proof.remaining
    assert managed["quota_reset_at"] == proof.reset
    assert managed.get("quota_mode") == ("unreported" if unreported else None)
    assert not managed.get("usage_balance_uncertain") and not managed.get("pending")
    assert updated[RECEIPT]["historical_usage"] == event
    assert managed["recent_usage"] == [event] and managed["successful_images_total"] == 70
    assert _selected(ledger, now) == (set() if paused else {identifier})
    assert reconcile_historical_quota(ledger, "source", 7, 91,
                                      inspect=lambda *_: pytest.fail("replayed probe")) == "already_reconciled"
