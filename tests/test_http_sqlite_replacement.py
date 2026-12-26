"""Exercise credential replacement while the previous binding owns an attempt."""
import time
from types import SimpleNamespace

import pytest

from cgimg import http_accounts, http_sqlite_admin
from cgimg.http_account_proof import Proof
from cgimg.http_managed_outcome import UpstreamIssue
from cgimg.http_managed_schema import M, timestamp
from cgimg.http_sqlite_generation import (
    claim_generation, finish_generation, generation_status, pending_generations, record_generation_debit,
    record_generation_rejection, record_submit_intent,
)
from cgimg.http_sqlite_ledger import LedgerUnavailable
from cgimg.http_sqlite_maintenance import claim_quota_recheck, complete_quota_recheck
from cgimg.http_sqlite_preflight import complete_last_image_preflight
from cgimg.http_sqlite_refresh import complete_refresh, reserve_refresh
from tests.test_http_managed import DIGEST, GET, PUT, command, ready, without_as_of
from tests.test_http_sqlite_admin import _assert_error, api, stores


def _replacement(revision=2):
    body = command(revision, reason="reauthorize")
    body["credentials"].update(access_token="fixture-new-access", refresh_token="fixture-new-refresh")
    return body


def _claimed(ledger, *, balance=2):
    original, account_id = ready()
    row, = http_accounts._read_all(migrate=False)
    now = time.time()
    row[M].update(quota_remaining=balance, quota_reset_at=timestamp(now + 120))
    ledger.insert_account(row)
    attempt = claim_generation(ledger, account_id, now + 60, clock=lambda: now)
    assert attempt
    return original, row, attempt, now


def _proof(remaining=2):
    return Proof("web-user", "sample@example.test", "personal", remaining, None)


@pytest.mark.parametrize("debited_first", [False, True])
def test_old_image_delivery_settles_before_new_binding_activates(api, debited_first):
    client, ledger = api
    original, row, attempt, now = _claimed(ledger)
    if debited_first:
        assert record_submit_intent(ledger, attempt)
        assert record_generation_debit(ledger, attempt)
    replacement = _replacement()
    accepted = client.put(PUT, json=replacement)
    assert accepted.status_code == 202
    details = accepted.json()["row"]
    assert (details["state"], details["active_revision"], details["accepted_revision"]) == ("draining", 1, 2)
    assert replacement["credentials"]["access_token"] not in accepted.text
    assert without_as_of(client.put(PUT, json=replacement).json()) == without_as_of(client.get(GET).json()) == without_as_of(accepted.json())
    _assert_error(client.put(PUT, json=original), 409, "stale_revision")
    token = row["access_token"]
    assert ledger.get_account(attempt.account_id)["access_token"] == token
    assert claim_generation(ledger, attempt.account_id, now + 40) is None
    assert claim_quota_recheck(ledger) is None
    if not debited_first:
        assert not record_submit_intent(ledger, attempt, expected_access_token="fixture-new-access")
        assert record_submit_intent(ledger, attempt, expected_access_token=token)
        assert record_generation_debit(ledger, attempt)
    assert not finish_generation(ledger, attempt, "used", delivered=True, worker_exited=False)
    assert finish_generation(ledger, attempt, "used", delivered=True, worker_exited=True)
    drained = ledger.get_account(attempt.account_id)[M]
    assert (drained["state"], drained["quota_remaining"], drained["successful_images_total"]) == (
        "pending_validation", 1, 1)
    assert pending_generations(ledger) == []
    validation = claim_quota_recheck(ledger)
    assert validation and validation.account_id == attempt.account_id
    assert complete_quota_recheck(ledger, validation, _proof(), worker_exited=True)
    updated = ledger.get_account(attempt.account_id)
    managed = updated[M]
    assert (managed["state"], managed["active_revision"], managed["credential_revision"]) == ("ready", 2, 2)
    assert managed["successful_images_total"] == 1 and updated["access_token"] == "fixture-new-access"
    assert client.put(PUT, json=replacement).status_code == 200


@pytest.mark.parametrize("rejected_first", [False, True])
def test_replacement_preserves_confirmed_rejection_and_retry_time(api, rejected_first):
    client, ledger = api
    _, _, attempt, now = _claimed(ledger)
    assert record_submit_intent(ledger, attempt, clock=lambda: now + 1)
    issue = UpstreamIssue("rate_limit", "generate", "web_generation", "quota_exhausted", 429, 180)

    def reject():
        assert record_generation_rejection(ledger, attempt, issue, rejected_submit=True, clock=lambda: now + 2)

    if rejected_first:
        reject()
    assert client.put(PUT, json=_replacement()).status_code == 202
    if not rejected_first:
        reject()
    assert ledger.get_account(attempt.account_id)[M]["state"] == "draining"
    assert finish_generation(ledger, attempt, "rejected", worker_exited=True, clock=lambda: now + 3)
    managed = ledger.get_account(attempt.account_id)[M]
    assert (managed["state"], managed["next_check_at"]) == ("pending_validation", timestamp(now + 182))
    assert managed["observation"]["managed_revision"] == 1
    assert claim_quota_recheck(ledger, clock=lambda: now + 181) is None
    assert claim_quota_recheck(ledger, clock=lambda: now + 183)


def test_revoke_takes_precedence_and_keeps_result_of_inflight_refresh(api):
    client, ledger = api
    _, row, attempt, _ = _claimed(ledger)
    assert reserve_refresh(ledger, attempt, expected_access_token=row["access_token"])
    replacement = _replacement()
    assert client.put(PUT, json=replacement).status_code == 202
    pause = command(3, "paused", "operator_pause")
    _assert_error(client.put(PUT, json=pause), 503, "account_store_unavailable")
    _assert_error(client.put(PUT, json=_replacement(4)), 503, "account_store_unavailable")
    assert generation_status(ledger, attempt).refresh_pending
    assert not finish_generation(ledger, attempt, "not_sent", worker_exited=True)
    refreshed = {"access_token": "fixture-refreshed-access", "refresh_token": "fixture-refreshed-refresh"}
    assert complete_refresh(ledger, attempt, refreshed, _proof())
    during = ledger.get_account(attempt.account_id)
    assert during["access_token"] == refreshed["access_token"]
    assert during[M]["pending"] == replacement["credentials"]
    assert not record_submit_intent(ledger, attempt, expected_access_token=refreshed["access_token"])
    assert finish_generation(ledger, attempt, "not_sent", worker_exited=True)
    settled = ledger.get_account(attempt.account_id)[M]
    assert (settled["state"], settled["accepted_revision"], settled["credential_revision"]) == ("paused", 3, 2)
    assert "pending" not in settled and claim_quota_recheck(ledger) is None
    assert client.put(PUT, json=pause).status_code == 200


@pytest.mark.parametrize("verified_first", [False, True])
def test_draining_old_last_image_keeps_required_preflight(api, verified_first):
    client, ledger = api
    _, _, attempt, _ = _claimed(ledger, balance=1)
    if verified_first:
        assert complete_last_image_preflight(ledger, attempt, _proof(1))
    assert client.put(PUT, json=_replacement()).status_code == 202
    if not verified_first:
        with pytest.raises(LedgerUnavailable, match="no longer current"):
            complete_last_image_preflight(ledger, attempt, _proof(1))
    assert record_submit_intent(ledger, attempt) is verified_first
    if not verified_first:
        assert finish_generation(ledger, attempt, "not_sent", worker_exited=True)
        assert ledger.get_account(attempt.account_id)[M]["state"] == "pending_validation"


def test_old_upload_rejection_does_not_quarantine_replacement(api):
    client, ledger = api
    _, _, attempt, _ = _claimed(ledger)
    assert client.put(PUT, json=_replacement()).status_code == 202
    work = SimpleNamespace(upload_token_revoked=True, image_lease="retained")
    assert finish_generation(ledger, attempt, "not_sent", worker_exited=True, work=work)
    managed = ledger.get_account(attempt.account_id)[M]
    assert managed["state"] == "pending_validation" and managed["quota_remaining"] == 2
    assert work.image_lease != "auth_rejected"
    assert not record_submit_intent(ledger, attempt)


def test_uncertain_generation_keeps_both_revisions_isolated(api):
    client, ledger = api
    _, _, attempt, now = _claimed(ledger)
    assert record_submit_intent(ledger, attempt)
    assert client.put(PUT, json=_replacement()).status_code == 202
    later = lambda: now + 61
    assert not finish_generation(ledger, attempt, "used", worker_exited=True, failure_code="worker_timeout",
                                 clock=later)
    assert claim_quota_recheck(ledger, clock=later) is None
    with pytest.raises(http_sqlite_admin.ProtocolError, match="account_store_unavailable"):
        http_sqlite_admin.receive(ledger, "auth-test", 7, _replacement(3), DIGEST, clock=later)
    assert pending_generations(ledger) == [attempt]
    assert ledger.get_account(attempt.account_id)[M]["state"] == "draining"


@pytest.mark.parametrize("table", ["generation_attempts", "managed_generation_evidence"])
def test_digest_write_failure_keeps_old_revision_and_reservation(api, table):
    _, ledger = api
    _, _, attempt, now = _claimed(ledger)
    if table == "managed_generation_evidence":
        assert record_submit_intent(ledger, attempt)
        assert record_generation_debit(ledger, attempt)
    original = ledger.get_account(attempt.account_id)
    with ledger._transaction(write=True) as db:
        db.execute(f"""
            CREATE TRIGGER fail_digest BEFORE UPDATE OF account_digest ON {table}
            BEGIN SELECT RAISE(ABORT, 'fixture digest write failure'); END
        """)
    with pytest.raises(LedgerUnavailable):
        http_sqlite_admin.receive(ledger, "auth-test", 7, _replacement(), DIGEST, clock=lambda: now + 1)
    assert ledger.get_account(attempt.account_id) == original
    assert pending_generations(ledger) == [attempt]
    assert claim_quota_recheck(ledger) is None
