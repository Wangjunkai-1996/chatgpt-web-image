"""Exercise terminal failure settlement with isolated accounts."""
from dataclasses import replace
import multiprocessing as mp
import os

import pytest

from cgimg.http_managed_outcome import UpstreamIssue
from cgimg.http_managed_schema import M, receipt, timestamp
from cgimg.http_sqlite_generation import (
    claim_generation, finish_generation, generation_status, pending_generations,
    record_generation_debit, record_generation_rejection, record_submit_intent,
)
from cgimg.http_sqlite_ledger import LedgerUnavailable, SqliteLedger
from tests.test_http_sqlite_generation import flow, ledger
from tests.test_http_sqlite_usage import _claim, scenario


def _upstream_quota_issue():
    return UpstreamIssue("rate_limit", "generate", "web_generation", "quota_exhausted", 429, delay=90)


def _persist_intent_then_exit(ledger, attempt):
    granted = record_submit_intent(ledger, attempt, clock=lambda: 110)
    os._exit(37 if granted else 38)


def test_interrupted_execution_keeps_pending_intent_across_connections(ledger, flow):
    claim, submit, finish = flow
    attempt = claim("a")
    ctx = mp.get_context("spawn")
    child = ctx.Process(target=_persist_intent_then_exit, args=(ledger, attempt))
    child.start()
    try:
        child.join(timeout=5)
        assert child.exitcode == 37
    finally:
        if child.is_alive():
            child.kill()
            child.join()
        child.close()
    reopened = SqliteLedger.open_readonly(ledger.path.parent, ledger.identity)
    assert pending_generations(reopened) == [attempt]
    assert generation_status(reopened, attempt).submit_intent_at == 110
    assert not record_submit_intent(ledger, attempt, clock=lambda: 201)
    assert not submit(attempt)
    assert not finish(attempt, None)
    assert claim_generation(ledger, "alias", 300, clock=lambda: 201) is None
    assert not finish(attempt, "used", failure_code="worker_failed")
    assert not finish(attempt, "rejected")
    assert pending_generations(reopened) == [attempt]


@pytest.mark.parametrize("invalidate_with", ["conflicting_evidence", "account_change"])
def test_invalidated_ordinary_evidence_keeps_alias_hold(ledger, flow, invalidate_with):
    claim, submit, finish = flow
    attempt = claim("a")
    assert submit(attempt)
    assert record_generation_debit(ledger, attempt, clock=lambda: 111)
    if invalidate_with == "conflicting_evidence":
        assert not record_generation_rejection(ledger, attempt, _upstream_quota_issue(),
                                               rejected_submit=True, clock=lambda: 112)
        assert generation_status(ledger, attempt).evidence_conflicted
        assert not finish(attempt, "used", delivered=True)
        assert not finish(attempt, "rejected")
    else:
        with ledger._transaction(write=True) as db:
            db.execute("UPDATE accounts SET payload = json_set(payload, '$.access_token', 'changed') WHERE id = 'a'")
        with pytest.raises(LedgerUnavailable, match="changed"):
            finish(attempt, "used", delivered=True)
    assert pending_generations(ledger) == [attempt]
    assert claim("alias") is None


def test_quota_rejection_requires_submit_proof_and_preserves_public_receipt(scenario, caplog):
    ledger, row, now = scenario
    attempt = _claim(ledger, row, now)
    issue = _upstream_quota_issue()
    assert not record_generation_rejection(ledger, attempt, issue, rejected_submit=True, clock=lambda: now + 1)
    assert record_submit_intent(ledger, attempt, clock=lambda: now + 2)
    assert not record_generation_rejection(ledger, attempt, issue, rejected_submit=False, clock=lambda: now + 3)
    assert not record_generation_rejection(ledger, attempt, replace(issue, code="upstream_429"),
                                        rejected_submit=True, clock=lambda: now + 3)
    assert not record_generation_rejection(ledger, attempt, replace(issue, status=429.0),
                                        rejected_submit=True, clock=lambda: now + 3)
    assert not finish_generation(ledger, attempt, "rejected", worker_exited=True, clock=lambda: now + 3)
    assert record_generation_rejection(ledger, attempt, issue, rejected_submit=True, clock=lambda: now + 3)
    assert record_generation_rejection(ledger, attempt, issue, rejected_submit=True, clock=lambda: now + 4)
    reopened = SqliteLedger.open_readonly(ledger.path.parent, ledger.identity)
    assert generation_status(reopened, attempt).confirmed_rejection_at == now + 3
    assert pending_generations(reopened) == [attempt]
    managed = ledger.get_account(attempt.account_id)[M]
    assert (managed["state"], managed["quota_remaining"], managed["next_check_at"]) == (
        "quota_wait", 0, timestamp(now + 93))
    assert managed["failures"] == 1
    assert managed["observation"]["http_status"] == 429
    assert not finish_generation(ledger, attempt, "rejected", worker_exited=False, clock=lambda: now + 5)
    assert finish_generation(ledger, attempt, "rejected", worker_exited=True, clock=lambda: now + 121)
    assert finish_generation(ledger, attempt, "rejected", worker_exited=True, clock=lambda: now + 122)
    assert generation_status(reopened, attempt).confirmed_debit_at is None
    state = receipt(ledger.get_account(attempt.account_id)[M])
    assert state["successful_images_total"] == 70
    (event,) = state["recent_usage"]
    assert (event["outcome"], event["charge"], event["code"], event["http_status"]) == (
        "failure", "unused", "quota_exhausted", 429)
    assert "slot" not in event
    assert pending_generations(reopened) == []
    assert claim_generation(ledger, attempt.account_id, now + 300, clock=lambda: now + 122) is None
    assert "image_worker_failure" not in caplog.text


def test_debited_image_failure_requires_exit_and_terminal_detail(scenario, caplog):
    ledger, row, now = scenario
    attempt = _claim(ledger, row, now)
    assert record_submit_intent(ledger, attempt, clock=lambda: now + 2)
    failure = {"worker_exited": True, "failure_code": "upscale_failed", "clock": lambda: now + 4}
    assert not finish_generation(ledger, attempt, "used", **failure)
    assert record_generation_debit(ledger, attempt, clock=lambda: now + 3)
    assert not finish_generation(ledger, attempt, "used", **{**failure, "worker_exited": False})
    assert not finish_generation(ledger, attempt, None, worker_exited=True, clock=lambda: now + 4)
    assert pending_generations(ledger) == [attempt]
    assert finish_generation(ledger, attempt, "used", **failure)
    assert finish_generation(ledger, attempt, "used", **failure)
    assert not finish_generation(ledger, attempt, "used", **{**failure, "failure_code": "worker_failed"})
    status = generation_status(ledger, attempt)
    assert (status.outcome, status.delivered, status.failure_code) == ("used", False, "upscale_failed")
    state = receipt(ledger.get_account(attempt.account_id)[M])
    assert (state["quota_remaining"], state["successful_images_total"], state["usage_revision"]) == (2, 70, 92)
    (event,) = state["recent_usage"]
    assert (event["outcome"], event["charge"], event["code"], event["slot"]) == (
        "failure", "used", "upscale_failed", 3)
    assert state["cycle_success_ranges"] == []
    assert pending_generations(ledger) == []
    assert "image_worker_failure" not in caplog.text


@pytest.mark.parametrize("rejection_first", [True, False])
def test_conflicting_verified_evidence_keeps_hold(scenario, rejection_first):
    ledger, row, now = scenario
    attempt = _claim(ledger, row, now)
    assert record_submit_intent(ledger, attempt, clock=lambda: now + 2)

    def reject(at):
        return record_generation_rejection(ledger, attempt, _upstream_quota_issue(), rejected_submit=True,
                                        clock=lambda: at)

    def debit(at):
        return record_generation_debit(ledger, attempt, clock=lambda: at)

    first, second = (reject, debit) if rejection_first else (debit, reject)
    assert first(now + 3)
    assert not second(now + 4)
    assert not first(now + 5)
    reopened = SqliteLedger.open_readonly(ledger.path.parent, ledger.identity)
    status = generation_status(reopened, attempt)
    assert status.evidence_conflicted
    assert not finish_generation(ledger, attempt, "used", delivered=True, worker_exited=True, clock=lambda: now + 6)
    assert not finish_generation(ledger, attempt, "rejected", worker_exited=True, clock=lambda: now + 6)
    state = receipt(ledger.get_account(attempt.account_id)[M])
    assert state["successful_images_total"] == 70
    assert state["recent_usage"] == []
    assert pending_generations(reopened) == [attempt]
