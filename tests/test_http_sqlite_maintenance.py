"""Verify SQLite quota rechecks with local synthetic account proofs."""
from dataclasses import replace

import pytest

from cgimg.http_account_proof import Proof
from cgimg.http_accounts import ID_FIELD
from cgimg.http_managed_schema import M, timestamp
from cgimg.http_quota_freshness import quota_checked_at
from cgimg.http_sqlite_backup import backup_ledger
from cgimg.http_sqlite_generation import claim_generation
from cgimg.http_sqlite_ledger import LedgerUnavailable
from cgimg.http_sqlite_maintenance import (
    claim_quota_recheck, complete_quota_recheck, read_quota_recheck, release_quota_recheck,
)
from cgimg.http_sqlite_snapshot_verify import frozen_state_sha256
from tests.test_http_sqlite_usage import scenario


def _proof(now):
    return Proof("synthetic-id", "SYNTHETIC@example.test", "personal", 2, timestamp(now + 3600), 5)


def test_commit_quota_proof_and_release_all_aliases(scenario):
    ledger, row, now = scenario
    account_id = row[ID_FIELD]
    ledger.insert_account(row)
    ledger.insert_account({ID_FIELD: "legacy", "user_id": row["user_id"], "access_token": "legacy-token"})
    assert claim_quota_recheck(ledger, clock=lambda: now + 10) is None
    lease = claim_quota_recheck(ledger, clock=lambda: now + 61)
    assert lease and lease.account_id == account_id
    assert read_quota_recheck(ledger, lease, clock=lambda: now + 62) == (
        row["access_token"], {"user_id": "synthetic-id", "email": "synthetic@example.test",
                              "workspace_id": "personal"}, now + 301)
    assert not ledger.release_reservation(account_id, lease.lease_id)
    assert claim_generation(ledger, "legacy", now + 300, clock=lambda: now + 62) is None
    assert claim_quota_recheck(ledger, clock=lambda: now + 62) is None
    proof = _proof(now)
    assert not complete_quota_recheck(ledger, lease, proof, worker_exited=False, clock=lambda: now + 63)
    assert complete_quota_recheck(ledger, lease, proof, worker_exited=True, clock=lambda: now + 63)
    assert not complete_quota_recheck(ledger, lease, proof, worker_exited=True, clock=lambda: now + 64)
    managed = ledger.get_account(account_id)[M]
    assert (managed["state"], managed["quota_remaining"], managed["quota_reset_at"]) == ("ready", 2, proof.reset)
    assert quota_checked_at(managed) == timestamp(now + 63, timespec="microseconds")
    assert managed["usage_revision"] == 91
    assert managed["successful_images_total"] == 70
    assert claim_quota_recheck(ledger, clock=lambda: now + 64) is None
    assert claim_generation(ledger, "legacy", now + 300, clock=lambda: now + 64)


@pytest.mark.parametrize("field", ["user_id", "email", "workspace_id"])
def test_mismatched_proof_marks_review_without_changing_quota(scenario, field):
    ledger, row, now = scenario
    ledger.insert_account(row)
    lease = claim_quota_recheck(ledger, clock=lambda: now + 61)
    proof = replace(_proof(now), **{field: "other"})
    assert complete_quota_recheck(ledger, lease, proof, worker_exited=True, clock=lambda: now + 62)
    managed = ledger.get_account(lease.account_id)[M]
    assert managed["state"] == "review_required"
    assert managed["quota_remaining"] == row[M]["quota_remaining"]
    assert managed["usage_revision"] == row[M]["usage_revision"]
    assert managed["observation"]["code"] == "identity_mismatch"


def test_expiry_and_backup_preserve_identity_hold(scenario, tmp_path):
    ledger, row, now = scenario
    account_id = row[ID_FIELD]
    ledger.insert_account(row)
    lease = claim_quota_recheck(ledger, duration=10, clock=lambda: now + 61)
    original_digest = frozen_state_sha256(ledger)
    assert not ledger.release_reservation(account_id, lease.lease_id)
    assert read_quota_recheck(ledger, lease, clock=lambda: now + 71) is None
    assert not complete_quota_recheck(ledger, lease, _proof(now), worker_exited=True, clock=lambda: now + 71)
    assert claim_quota_recheck(ledger, clock=lambda: now + 72) is None
    assert not release_quota_recheck(ledger, lease, worker_exited=False)
    copied = backup_ledger(ledger, tmp_path / "backup")
    assert frozen_state_sha256(copied) == original_digest
    assert claim_quota_recheck(copied, clock=lambda: now + 75) is None
    assert release_quota_recheck(ledger, lease, worker_exited=True)
    successor = claim_quota_recheck(ledger, clock=lambda: now + 76)
    assert successor and successor != lease
    assert not release_quota_recheck(ledger, lease, worker_exited=True)


def test_write_failure_leaves_proof_unpublished_and_hold_intact(scenario):
    ledger, row, now = scenario
    ledger.insert_account(row)
    lease = claim_quota_recheck(ledger, clock=lambda: now + 61)
    with ledger._transaction(write=True) as db:
        db.execute("""
            CREATE TRIGGER fail_maintenance_release BEFORE DELETE ON reservations
            BEGIN SELECT RAISE(ABORT, 'fixture release write failure'); END
        """)
    with pytest.raises(LedgerUnavailable, match="unavailable"):
        complete_quota_recheck(ledger, lease, _proof(now), worker_exited=True, clock=lambda: now + 62)
    assert ledger.get_account(lease.account_id) == row
    assert read_quota_recheck(ledger, lease, clock=lambda: now + 63) is not None


def test_changed_account_cannot_supply_credentials_or_apply_proof(scenario):
    ledger, row, now = scenario
    ledger.insert_account(row)
    lease = claim_quota_recheck(ledger, clock=lambda: now + 61)
    with ledger._transaction(write=True) as db:
        db.execute("UPDATE accounts SET payload = json_set(payload, '$.access_token', 'fixture-new-token')")
    with pytest.raises(LedgerUnavailable, match="account changed"):
        read_quota_recheck(ledger, lease, clock=lambda: now + 62)
    with pytest.raises(LedgerUnavailable, match="account changed"):
        complete_quota_recheck(ledger, lease, _proof(now), worker_exited=True, clock=lambda: now + 62)
    assert not ledger.release_reservation(lease.account_id, lease.lease_id)
    assert ledger.get_account(lease.account_id)["access_token"] == "fixture-new-token"
