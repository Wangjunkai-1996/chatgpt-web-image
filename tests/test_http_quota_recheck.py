"""Bounded maintenance recovery when upstream omits image quota evidence."""
from datetime import datetime

import pytest

from cgimg import http_accounts as store, http_managed as managed, http_upstream as upstream
from cgimg import http_managed_outcome as outcome
from cgimg.http_leases import LeaseBusy
from tests.test_http_managed import command, ready, receipt, receive

ME = {"id": "web-user", "email": "sample@example.test"}
FREE = {"account_structure": "personal", "account_id": "personal", "plan_type": "free"}
PROOF = upstream.Proof("web-user", "sample@example.test", "personal", 3, None)


@pytest.fixture
def clock(tmp_path, monkeypatch):
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path))
    now = [1_800_000_000.0]
    monkeypatch.setattr(outcome.time, "time", lambda: now[0])
    monkeypatch.setattr(outcome.random, "uniform", lambda *_: 6 * 3600)
    return now


def missing_quota(_work):
    return upstream.parse_proof(ME, FREE, {"limits_progress": []})


@pytest.mark.parametrize("init", [
    None, {}, {"limits_progress": {}},
    {"limits_progress": [{"feature_name": "other", "remaining": 3}]},
    {"limits_progress": [{"feature_name": "image_gen", "remaining": 3}] * 2},
    *({"limits_progress": [{"feature_name": "image_gen", "remaining": value}]}
      for value in (None, True, -1, "3")),
])
def test_missing_or_invalid_quota_is_transient_evidence(init):
    with pytest.raises(managed.UpstreamIssue) as raised:
        upstream.parse_proof(ME, FREE, init)
    issue = raised.value
    assert (issue.kind, issue.stage, issue.endpoint, issue.code) == (
        "transient", "quota", "web_conversation_init", "quota_unknown")


def test_pending_validation_rechecks_without_reauthorization(clock, monkeypatch):
    receive(command())
    work = managed.claim_maintenance()
    monkeypatch.setattr(upstream, "inspect", missing_quota)
    upstream.perform_maintenance(work)
    row = receipt()
    assert row["state"] == "pending_validation" and row["active_revision"] == 0
    assert row["next_check_at"] == managed.timestamp(clock[0] + 60)
    assert "pending" in store._read_all()[0][managed.M]
    assert store.load_dispatch_accounts() == []
    assert managed.claim_maintenance() is None

    clock[0] += 60
    retry = managed.claim_maintenance()
    assert retry.purpose == "validate"
    assert retry.operation_id == work.operation_id
    monkeypatch.setattr(upstream, "inspect", lambda _: PROOF)
    upstream.perform_maintenance(retry)
    row = receipt()
    assert row["state"] == "ready" and row["quota_remaining"] == 3
    assert row["observation"] is None and row["active_revision"] == 1
    assert "pending" not in store._read_all()[0][managed.M]
    generated = managed.claim_generation(work.account_id, 90)
    managed.release(generated)


@pytest.mark.parametrize("installed", [False, True])
def test_quota_rechecks_stop_after_third_failure_and_replay_keeps_budget(clock, monkeypatch, installed):
    if installed:
        body, account_id = ready()
        clock[0] = datetime.fromisoformat(receipt()["next_check_at"]).timestamp()
    else:
        body = command()
        receive(body)
        account_id = store._read_all()[0][store.ID_FIELD]
    monkeypatch.setattr(upstream, "inspect", missing_quota)

    for delay in (60, 120, None):
        work = managed.claim_maintenance()
        assert work is not None
        upstream.perform_maintenance(work)
        row = receipt()
        assert row["state"] == ("review_required" if delay is None else
                                 "quota_wait" if installed else "pending_validation")
        assert row["quota_remaining"] == (2 if installed else None)
        assert row["next_check_at"] == (None if delay is None else managed.timestamp(clock[0] + delay))
        assert store.load_dispatch_accounts() == []
        with pytest.raises(LeaseBusy):
            managed.claim_generation(account_id, 90)
        assert receive(body) == (200, row)
        assert managed.claim_maintenance() is None
        if delay is not None:
            clock[0] += delay

    assert "pending" not in store._read_all()[0][managed.M]
    clock[0] += 86400
    assert managed.claim_maintenance() is None
    receive(command(2, reason="reauthorize"))
    upstream.perform_maintenance(managed.claim_maintenance())
    assert receipt()["state"] == "pending_validation"
    assert receipt()["next_check_at"] == managed.timestamp(clock[0] + 60)


def test_successful_maintenance_resets_missing_quota_budget(clock, monkeypatch):
    _, account_id = ready()
    clock[0] = datetime.fromisoformat(receipt()["next_check_at"]).timestamp()
    monkeypatch.setattr(upstream, "inspect", missing_quota)
    for delay in (60, 120):
        upstream.perform_maintenance(managed.claim_maintenance())
        clock[0] += delay
    monkeypatch.setattr(upstream, "inspect", lambda _: PROOF)
    upstream.perform_maintenance(managed.claim_maintenance())
    assert receipt()["state"] == "ready" and receipt()["observation"] is None
    generated = managed.claim_generation(account_id, 90)
    managed.release(generated)

    clock[0] = datetime.fromisoformat(receipt()["next_check_at"]).timestamp()
    monkeypatch.setattr(upstream, "inspect", missing_quota)
    upstream.perform_maintenance(managed.claim_maintenance())
    assert receipt()["state"] == "quota_wait"
    assert receipt()["next_check_at"] == managed.timestamp(clock[0] + 60)


@pytest.mark.parametrize("fault,expected_state,expected_kind", [
    ("identity", "review_required", "identity_conflict"),
    ("paid", "review_required", "plan_paid"),
    ("auth", "reauth_required", "auth_invalid"),
])
def test_unknown_quota_does_not_override_identity_plan_or_auth(clock, monkeypatch, fault, expected_state, expected_kind):
    ready()
    clock[0] = datetime.fromisoformat(receipt()["next_check_at"]).timestamp()

    def inspect(_work):
        if fault == "auth":
            raise upstream.classify(401, {}, "identity", "web_me")
        return upstream.parse_proof({} if fault == "identity" else ME,
                                    FREE | {"plan_type": "plus"} if fault == "paid" else FREE, {})

    monkeypatch.setattr(upstream, "inspect", inspect)
    upstream.perform_maintenance(managed.claim_maintenance())
    row = receipt()
    assert row["state"] == expected_state and row["observation"]["kind"] == expected_kind
    assert row["next_check_at"] is None
    assert managed.claim_maintenance() is None


def test_verified_zero_keeps_generation_blocked_and_uses_normal_quota_schedule(clock, monkeypatch):
    _, account_id = ready()
    clock[0] = datetime.fromisoformat(receipt()["next_check_at"]).timestamp()
    monkeypatch.setattr(upstream, "inspect", missing_quota)
    upstream.perform_maintenance(managed.claim_maintenance())
    clock[0] += 60
    monkeypatch.setattr(upstream, "inspect", lambda _: upstream.Proof("web-user", "sample@example.test", "personal", 0, None))
    upstream.perform_maintenance(managed.claim_maintenance())
    row = receipt()
    assert row["state"] == "quota_wait" and row["quota_remaining"] == 0
    assert row["observation"] is None and row["next_check_at"] == managed.timestamp(clock[0] + 3600)
    with pytest.raises(LeaseBusy):
        managed.claim_generation(account_id, 90)
    clock[0] += 3600
    monkeypatch.setattr(upstream, "inspect", missing_quota)
    upstream.perform_maintenance(managed.claim_maintenance())
    assert receipt()["next_check_at"] == managed.timestamp(clock[0] + 60)


def test_old_maintenance_cannot_quarantine_a_new_validation(clock, monkeypatch):
    ready()
    clock[0] = datetime.fromisoformat(receipt()["next_check_at"]).timestamp()
    work = managed.claim_maintenance()
    assert receive(command(2, reason="reauthorize"))[1]["state"] == "draining"
    monkeypatch.setattr(upstream, "inspect", missing_quota)
    upstream.perform_maintenance(work)
    row = receipt()
    assert row["state"] == "pending_validation" and row["accepted_revision"] == 2
    assert row["observation"] is None and row["next_check_at"] is None
    assert "pending" in store._read_all()[0][managed.M]
    upstream.perform_maintenance(managed.claim_maintenance())
    assert receipt()["state"] == "pending_validation"
    assert receipt()["next_check_at"] == managed.timestamp(clock[0] + 60)
