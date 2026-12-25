"""Generation state transitions and restart checks using synthetic accounts."""
from dataclasses import replace
from functools import partial
import multiprocessing as mp
import os
import sqlite3
import time

import pytest

from cgimg.http_accounts import ID_FIELD
from cgimg.http_managed_outcome import UpstreamIssue
from cgimg.http_sqlite_generation import (
    block_generation_submission, claim_generation, finish_generation, generation_status,
    pending_generations, record_generation_debit, record_generation_rejection, record_submit_intent,
)
from cgimg.http_sqlite_ledger import LedgerBusy, LedgerUnavailable, SqliteLedger, initialize_isolated


_QUOTA_REJECTION = UpstreamIssue("rate_limit", "generate", "web_generation", "quota_exhausted", 429)


@pytest.fixture
def ledger(tmp_path):
    result = initialize_isolated(tmp_path / "isolated", "synthetic")
    for account in ("a", "alias"):
        result.insert_account({ID_FIELD: account, "access_token": account, "user_id": "synthetic"})
    return result


@pytest.fixture
def flow(ledger):
    return (
        partial(claim_generation, ledger, expires_at=200, clock=lambda: 100),
        partial(record_submit_intent, ledger, clock=lambda: 110),
        partial(finish_generation, ledger, worker_exited=True, clock=lambda: 210),
    )


def test_debit_and_settlement_wait_for_writer_without_replaying_work(ledger, flow, monkeypatch):
    from cgimg import http_sqlite_ledger
    from types import SimpleNamespace

    claim, submit, finish = flow
    attempt = claim("a")
    assert submit(attempt)
    rival = sqlite3.connect(ledger.path, isolation_level=None)
    try:
        monkeypatch.setattr(http_sqlite_ledger, "_SQLITE_WAIT_SECONDS", 0)
        monkeypatch.setattr(http_sqlite_ledger, "time", SimpleNamespace(
            monotonic=time.monotonic, sleep=lambda _: rival.rollback()))
        rival.execute("BEGIN IMMEDIATE")
        assert record_generation_debit(ledger, attempt, clock=lambda: 111)
        rival.execute("BEGIN IMMEDIATE")
        assert finish(attempt, "used", delivered=True)
        assert generation_status(ledger, attempt).delivered
    finally:
        rival.close()


def test_atomic_claim_and_idempotent_terminal_evidence(ledger, flow):
    claim, submit, finish = flow
    attempt = claim("a")
    account = ledger.get_account("a")
    assert claim("alias") is None
    assert pending_generations(ledger) == [attempt]
    with ledger._transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM generation_attempts").fetchone() == (1,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    wrong = replace(attempt, lease_id="wrong")
    assert generation_status(ledger, wrong) is None
    assert not submit(wrong)
    assert not record_generation_debit(ledger, attempt, clock=lambda: 111)
    assert submit(attempt)
    assert not submit(attempt)
    assert not record_generation_debit(ledger, wrong, clock=lambda: 111)
    assert not ledger.release_reservation(attempt.account_id, attempt.lease_id)
    assert not finish(attempt, "not_sent")
    assert not finish(attempt, "used", delivered=True)
    assert record_generation_debit(ledger, attempt, clock=lambda: 111)
    assert record_generation_debit(ledger, attempt, clock=lambda: 112)
    reopened = SqliteLedger.open_readonly(ledger.path.parent, ledger.identity)
    assert generation_status(reopened, attempt).confirmed_debit_at == 111
    assert not finish(attempt, "used", delivered=True, clock=lambda: 110)
    assert not finish(attempt, "used", delivered=True, worker_exited=False)
    assert finish(attempt, "used", delivered=True)
    assert finish(attempt, "used", delivered=True)
    assert not finish(attempt, "used", delivered=False)
    status = generation_status(ledger, attempt)
    assert (status.outcome, status.delivered, status.finished_at) == ("used", True, 210)
    assert ledger.get_account("a") == account

    successor = claim("alias")
    assert finish(attempt, "used", delivered=True)
    assert not submit(attempt)
    assert pending_generations(ledger) == [successor]
    assert claim("a") is None


@pytest.mark.parametrize("sent_first", [False, True])
def test_cancellation_and_submit_order_preserve_hold(ledger, flow, sent_first):
    claim, submit, finish = flow
    attempt = claim("a")
    account = ledger.get_account("a")
    if sent_first:
        assert submit(attempt)
    assert block_generation_submission(ledger, attempt)
    assert not block_generation_submission(ledger, attempt)
    assert not submit(attempt)
    assert claim("alias") is None
    if sent_first:
        assert not finish(attempt, "not_sent")
        assert not finish(attempt, "rejected")
        assert not record_generation_rejection(ledger, attempt, _QUOTA_REJECTION, clock=lambda: 111)
        assert record_generation_rejection(ledger, attempt, _QUOTA_REJECTION,
                                           rejected_submit=True, clock=lambda: 111)
        reopened = SqliteLedger.open_readonly(ledger.path.parent, ledger.identity)
        assert generation_status(reopened, attempt).confirmed_rejection_at == 111
        assert finish(attempt, "rejected")
    else:
        assert not finish(attempt, "rejected")
        assert finish(attempt, "not_sent")
    assert ledger.get_account("a") == account
    assert claim("alias") is not None


def test_expired_or_changed_account_cannot_obtain_submit_intent(ledger, flow):
    claim, submit, _ = flow
    assert claim_generation(ledger, "a", 100, clock=lambda: 100) is None
    attempt = claim("a")
    assert not record_submit_intent(ledger, attempt, clock=lambda: 200)
    with ledger._transaction(write=True) as db:
        db.execute("UPDATE accounts SET payload = json_set(payload, '$.access_token', 'changed') WHERE id = 'a'")
    assert not submit(attempt)
    assert claim("alias") is None
    assert generation_status(ledger, attempt).submit_intent_at is None


def test_expiry_during_commit_preserves_intent_without_grant(ledger, flow):
    claim, submit, finish = flow
    attempt = claim("a")
    assert not record_submit_intent(ledger, attempt, clock=iter((199, 200)).__next__)
    assert generation_status(ledger, attempt).submit_intent_at == 199
    assert not submit(attempt)
    assert not finish(attempt, "not_sent")
    assert claim("alias") is None


def _submit_after_barrier(ledger, attempt, barrier):
    barrier.wait(timeout=3)
    deadline = time.monotonic() + 2
    while True:
        try:
            granted = record_submit_intent(ledger, attempt, clock=lambda: 110)
            os._exit(37 if granted else 38)
        except LedgerBusy:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.005)


def test_only_one_process_can_obtain_submit_permission(ledger, flow):
    claim, _, _ = flow
    attempt = claim("a")
    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(2)
    children = [ctx.Process(target=_submit_after_barrier, args=(ledger, attempt, barrier)) for _ in range(2)]
    for child in children:
        child.start()
    try:
        for child in children:
            child.join(timeout=5)
            assert child.exitcode in (37, 38)
        assert sorted(child.exitcode for child in children) == [37, 38]
    finally:
        for child in children:
            if child.is_alive():
                child.kill()
                child.join()
            child.close()
    assert generation_status(ledger, attempt).submit_intent_at == 110
    assert pending_generations(ledger) == [attempt]


def test_failed_terminal_transaction_keeps_record_and_alias_hold(ledger, flow):
    claim, submit, finish = flow
    attempt = claim("a")
    assert submit(attempt)
    assert record_generation_debit(ledger, attempt, clock=lambda: 111)
    with ledger._transaction(write=True) as db:
        with pytest.raises(sqlite3.IntegrityError, match="no verified outcome"):
            db.execute("DELETE FROM reservations")
        db.execute("""
            CREATE TRIGGER fail_release BEFORE DELETE ON reservations
            BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END
        """)
    with pytest.raises(LedgerUnavailable):
        finish(attempt, "used", failure_code="worker_failed")
    status = generation_status(ledger, attempt)
    assert (status.outcome, status.finished_at) == (None, None)
    assert claim("alias") is None
    with ledger._transaction(write=True) as db:
        db.execute("DROP TRIGGER fail_release")
    assert finish(attempt, "used", failure_code="worker_failed")
    assert claim("alias") is not None
