"""Verify last-image proof and submission use the same durable attempt."""
from dataclasses import replace

import pytest

from cgimg.http_account_proof import Proof
from cgimg.http_capacity import RequestDeadlineExceeded
from cgimg.http_managed_outcome import UpstreamIssue
from cgimg.http_managed_schema import M, timestamp
from cgimg.http_sqlite_generation import (
    block_generation_submission, claim_generation, finish_generation, generation_status,
    pending_generations, record_managed_debit, record_submit_intent,
)
from cgimg.http_sqlite_ledger import LedgerUnavailable, SqliteLedger
from cgimg.http_sqlite_preflight import complete_last_image_preflight, last_image_identity
from tests.test_http_sqlite_usage import _claim, scenario


def _case(scenario, fresh):
    ledger, row, now = scenario
    managed = row[M]
    managed["quota_remaining"] = 1
    proof = Proof(managed["web_user_id"], managed["email"], managed["workspace_id"], fresh,
                  None if fresh is None else timestamp(now + 360), None if fresh is None else 5)
    return ledger, _claim(ledger, row, now), proof, now


@pytest.mark.parametrize("fresh", [0, 1, 3, None])
def test_fresh_proof_changes_balance_and_controls_submission(scenario, fresh):
    ledger, attempt, proof, now = _case(scenario, fresh)
    read = SqliteLedger.open_readonly(ledger.path.parent, ledger.identity)
    assert last_image_identity(read, attempt, clock=lambda: now + 2) == {
        "user_id": proof.user_id, "workspace_id": proof.workspace_id, "email": proof.email,
    }
    assert not record_submit_intent(ledger, attempt, clock=lambda: now + 2)
    assert complete_last_image_preflight(ledger, attempt, proof, clock=lambda: now + 3)
    assert not complete_last_image_preflight(ledger, attempt, proof, clock=lambda: now + 4)
    assert last_image_identity(read, attempt, clock=lambda: now + 4) is None
    managed = read.get_account(attempt.account_id)[M]
    assert managed["quota_remaining"] == fresh
    assert managed["quota_checked_at"] == timestamp(now + 3, timespec="microseconds")
    assert managed["usage_revision"] == 91
    if fresh == 0:
        assert managed["state"] == "quota_wait"
        assert not record_submit_intent(ledger, attempt, clock=lambda: now + 5)
        assert finish_generation(ledger, attempt, "not_sent", worker_exited=True, clock=lambda: now + 5)
        assert pending_generations(read) == []
    else:
        assert managed.get("quota_mode") == ("unreported" if fresh is None else None)
        assert not record_submit_intent(ledger, attempt, clock=lambda: now + 2)
        assert record_submit_intent(ledger, attempt, clock=lambda: now + 5)
        assert record_managed_debit(ledger, attempt, clock=lambda: now + 6)
        assert read.get_account(attempt.account_id)[M]["quota_remaining"] == (fresh - 1 if fresh else None)


@pytest.mark.parametrize("change", ["expired", "blocked", "rotated", "identity_mismatch"])
def test_old_or_mismatched_proof_cannot_update_account(scenario, change):
    ledger, attempt, proof, now = _case(scenario, 1)
    checked_at = now + 2
    if change == "expired":
        checked_at = now + 120
    elif change == "blocked":
        assert block_generation_submission(ledger, attempt)
    elif change == "rotated":
        with ledger._transaction(write=True) as db:
            db.execute("UPDATE accounts SET payload=json_set(payload, '$.access_token', 'rotated') WHERE id=?",
                       (attempt.account_id,))
    else:
        proof = replace(proof, workspace_id="different-workspace")
    before = ledger.get_account(attempt.account_id)
    with pytest.raises(UpstreamIssue if change == "identity_mismatch" else LedgerUnavailable):
        complete_last_image_preflight(ledger, attempt, proof, clock=lambda: checked_at)
    assert ledger.get_account(attempt.account_id) == before
    assert generation_status(ledger, attempt).submit_intent_at is None
    assert not record_submit_intent(ledger, attempt, clock=lambda: checked_at)
    assert pending_generations(ledger) == [attempt]


def test_claim_rolls_back_if_budget_expires_during_reservation(scenario):
    ledger, row, now = scenario
    ledger.insert_account(row)
    ticks = iter([0, 0, 1])
    with pytest.raises(RequestDeadlineExceeded):
        claim_generation(ledger, row["_cgimg_http_id"], now + 20, clock=lambda: now + 1,
                         monotonic_deadline=1, monotonic=lambda: next(ticks))
    assert pending_generations(ledger) == []
    assert claim_generation(ledger, row["_cgimg_http_id"], now + 20, clock=lambda: now + 1) is not None


def test_quota_update_rolls_back_when_recording_proof_fails(scenario):
    ledger, attempt, proof, now = _case(scenario, 3)
    before = ledger.get_account(attempt.account_id)
    with ledger._transaction(write=True) as db:
        db.execute("""
            CREATE TRIGGER fail_preflight BEFORE UPDATE OF preflight_completed_at ON generation_attempts
            BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END
        """)
    with pytest.raises(LedgerUnavailable):
        complete_last_image_preflight(ledger, attempt, proof, clock=lambda: now + 3)
    assert ledger.get_account(attempt.account_id) == before
    assert not record_submit_intent(ledger, attempt, clock=lambda: now + 4)
    assert pending_generations(ledger) == [attempt]
