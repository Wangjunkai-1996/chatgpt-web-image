"""Exercise managed generation debit and successful delivery using synthetic proof."""
import time
from uuid import uuid4

import pytest

from cgimg import http_accounts, http_managed, http_managed_usage
from cgimg.http_account_proof import Proof
from cgimg.http_accounts import ID_FIELD
from cgimg.http_managed_schema import M, timestamp
from cgimg.http_sqlite_generation import (
    claim_generation, finish_generation, generation_status, pending_generations,
    record_managed_debit, record_submit_intent,
)
from cgimg.http_sqlite_ledger import LedgerUnavailable, SqliteLedger, initialize_isolated


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path / "synthetic-json"))
    monkeypatch.delenv("CGIMG_HTTP_RELEASE_STATE", raising=False)
    http_managed.receive("source", 7, {
        "expected_target_instance": "target", "operation_id": str(uuid4()), "managed_revision": 1,
        "desired_state": "active", "reason": "enroll", "permanent": False,
        "credentials": {"expected_email": "synthetic@example.test", "access_token": "synthetic-access",
                        "refresh_token": "synthetic-refresh"},
    }, b"s" * 32)
    work = http_managed.claim_maintenance()
    now = int(time.time())
    reset = timestamp(now + 60)
    http_managed.complete_validation(work, Proof("synthetic-id", "synthetic@example.test", "personal", 3, reset, 5))
    row, = http_accounts._read_all(migrate=False)
    row[M].update(successful_images_through_seq=80, successful_images_total=70, usage_revision=90)
    ledger = initialize_isolated(tmp_path / "synthetic-sqlite", "synthetic")
    return ledger, row, now


def _claim(ledger, row, now):
    ledger.insert_account(row)
    return claim_generation(ledger, row[ID_FIELD], now + 120, clock=lambda: now + 1)


def _state(ledger, account_id):
    return http_managed_usage.receipt(ledger.get_account(account_id)[M])


def test_confirmed_managed_debit_and_success_are_independently_idempotent(scenario):
    ledger, row, now = scenario
    attempt = _claim(ledger, row, now)
    assert not record_managed_debit(ledger, attempt, clock=lambda: now + 3)
    assert record_submit_intent(ledger, attempt, clock=lambda: now + 2)
    assert not finish_generation(ledger, attempt, "used", worker_exited=True, delivered=True,
                                 clock=lambda: now + 3)
    assert record_managed_debit(ledger, attempt, clock=lambda: now + 3)
    reopened = SqliteLedger.open_readonly(ledger.path.parent, ledger.identity)
    assert generation_status(reopened, attempt).confirmed_debit_at == now + 3
    assert pending_generations(reopened) == [attempt]
    assert record_managed_debit(ledger, attempt, clock=lambda: now + 4)
    assert ledger.get_account(attempt.account_id)[M]["quota_remaining"] == 2
    assert _state(ledger, attempt.account_id)["successful_images_total"] == 70
    assert not finish_generation(ledger, attempt, "used", worker_exited=True, clock=lambda: now + 4)
    assert finish_generation(ledger, attempt, "used", worker_exited=True, delivered=True,
                             clock=lambda: now + 4)
    assert finish_generation(ledger, attempt, "used", worker_exited=True, delivered=True,
                             clock=lambda: now + 5)
    assert record_managed_debit(ledger, attempt, clock=lambda: now + 6)
    state = _state(ledger, attempt.account_id)
    assert state["successful_images_total"] == 71
    assert state["usage_revision"] == 92
    (event,) = state["recent_usage"]
    assert (event["outcome"], event["charge"], event["slot"]) == ("success", "used", 3)
    assert ledger.get_account(attempt.account_id)[M]["quota_remaining"] == 2
    assert pending_generations(reopened) == []


@pytest.mark.parametrize("missing_reset", [False, True])
def test_missing_or_expired_cycle_marks_quota_uncertain(scenario, missing_reset):
    ledger, row, now = scenario
    if missing_reset:
        row[M]["quota_reset_at"] = None
    attempt = _claim(ledger, row, now)
    assert record_submit_intent(ledger, attempt, clock=lambda: now + 2)
    assert record_managed_debit(ledger, attempt, clock=lambda: now + 61)
    assert finish_generation(ledger, attempt, "used", worker_exited=True, delivered=True,
                             clock=lambda: now + 62)
    managed = ledger.get_account(attempt.account_id)[M]
    assert managed["quota_remaining"] == 3
    assert managed["usage_balance_uncertain"]
    assert managed["state"] == "quota_wait"
    state = _state(ledger, attempt.account_id)
    assert state["successful_images_total"] == 71
    assert "slot" not in state["recent_usage"][0]


def test_debit_and_balance_rollback_together(scenario):
    ledger, row, now = scenario
    attempt = _claim(ledger, row, now)
    assert record_submit_intent(ledger, attempt, clock=lambda: now + 2)
    with ledger._transaction(write=True) as db:
        db.execute("""
            CREATE TRIGGER synthetic_failure BEFORE INSERT ON managed_generation_evidence
            BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END
        """)
    with pytest.raises(LedgerUnavailable):
        record_managed_debit(ledger, attempt, clock=lambda: now + 3)
    assert generation_status(ledger, attempt).confirmed_debit_at is None
    assert ledger.get_account(attempt.account_id)[M]["quota_remaining"] == 3
    assert pending_generations(ledger) == [attempt]
    with ledger._transaction(write=True) as db:
        db.execute("DROP TRIGGER synthetic_failure")
    assert record_managed_debit(ledger, attempt, clock=lambda: now + 4)


def test_failed_release_rolls_back_success_and_preserves_old_checkpoint(scenario):
    ledger, row, now = scenario
    old_event = {"seq": 85, "at": timestamp(now - 1), "outcome": "success", "charge": "used"}
    row[M]["recent_usage"] = [old_event]
    attempt = _claim(ledger, row, now)
    assert record_submit_intent(ledger, attempt, clock=lambda: now + 2)
    assert record_managed_debit(ledger, attempt, clock=lambda: now + 3)
    before = ledger.get_account(attempt.account_id)[M]
    assert http_managed_usage.receipt(before)["successful_images_total"] == 71
    with ledger._transaction(write=True) as db:
        db.execute("""
            CREATE TRIGGER fail_release BEFORE DELETE ON reservations
            BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END
        """)
    with pytest.raises(LedgerUnavailable):
        finish_generation(ledger, attempt, "used", worker_exited=True, delivered=True,
                          clock=lambda: now + 4)
    assert ledger.get_account(attempt.account_id)[M] == before
    status = generation_status(ledger, attempt)
    assert (status.outcome, status.finished_at, status.confirmed_debit_at) == (None, None, now + 3)
    assert pending_generations(ledger) == [attempt]
    with ledger._transaction(write=True) as db:
        db.execute("DROP TRIGGER fail_release")
    assert finish_generation(ledger, attempt, "used", worker_exited=True, delivered=True,
                             clock=lambda: now + 5)
    after = ledger.get_account(attempt.account_id)[M]
    assert (after["successful_images_total"], after["successful_images_through_seq"]) == (72, 92)
    assert after["recent_usage"][0] == old_event
    assert pending_generations(ledger) == []


@pytest.mark.parametrize("change_before_debit", [True, False])
def test_changed_account_requires_reconciliation_without_losing_hold(scenario, change_before_debit):
    ledger, row, now = scenario
    attempt = _claim(ledger, row, now)
    assert record_submit_intent(ledger, attempt, clock=lambda: now + 2)
    if not change_before_debit:
        assert record_managed_debit(ledger, attempt, clock=lambda: now + 3)
    with ledger._transaction(write=True) as db:
        db.execute("""
            UPDATE accounts SET payload = json_set(
                payload, '$._cgimg_managed.quota_reset_at', ?, '$._cgimg_managed.quota_remaining', 5)
            WHERE id = ?
        """, (timestamp(now + 120), attempt.account_id))
    with pytest.raises(LedgerUnavailable, match="changed"):
        if change_before_debit:
            record_managed_debit(ledger, attempt, clock=lambda: now + 4)
        else:
            finish_generation(ledger, attempt, "used", worker_exited=True, delivered=True,
                              clock=lambda: now + 4)
    assert ledger.get_account(attempt.account_id)[M]["quota_remaining"] == 5
    assert _state(ledger, attempt.account_id)["successful_images_total"] == 70
    assert pending_generations(ledger) == [attempt]
