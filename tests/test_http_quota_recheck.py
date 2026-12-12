"""Bounded maintenance recovery when upstream omits image quota evidence."""
from datetime import datetime
from types import SimpleNamespace

import pytest

from cgimg import http_accounts as store, http_managed as managed, http_managed_usage as usage, http_upstream as upstream
from cgimg import http_managed_outcome as outcome
from cgimg import http_maintenance
from cgimg.http_capacity import PreSubmissionRejection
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
        assert row["quota_remaining"] is None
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


def test_crossed_reset_blocks_existing_worker_and_rechecks_once(clock):
    receive(command())
    check = managed.claim_maintenance()
    reset = managed.timestamp(clock[0] + 30)
    proof = upstream.Proof("web-user", "sample@example.test", "personal", 2, reset)
    managed.complete_validation(check, proof)
    account_id = check.account_id
    work = managed.claim_generation(account_id, 90)
    assert receipt()["dispatch_block_reason"] == "generation_lease"
    clock[0] += 30
    with pytest.raises(PreSubmissionRejection, match="quota_stale"):
        managed.mark_submit(work)
    row = receipt()
    assert (row["state"], row["quota_remaining"], row["dispatch_block_reason"]) == (
        "quota_wait", None, "quota_stale")
    assert row["quota_recheck_not_before"] == managed.timestamp(clock[0] + 60)
    assert store._read_all()[0][managed.M]["state"] == "ready"
    assert usage.finish(work, "quota_stale", require_unsubmitted=True) == "released"
    check = managed.claim_maintenance()
    managed.complete_maintenance(check, proof)
    managed.release(check)
    assert receipt()["quota_remaining"] == 2
    assert managed.claim_maintenance() is None


def test_same_second_old_writer_invalidates_last_image_quota(clock):
    receive(command())
    check = managed.claim_maintenance()
    managed.complete_validation(check, upstream.Proof("web-user", "sample@example.test", "personal", 1, None))
    row = receipt()
    assert row["quota_checked_at"] == "2027-01-15T08:00:00.000000Z"
    with store._locked():
        rows = store._read_all()
        rows[0][managed.M]["checked_at"] = managed.timestamp(clock[0])
        store._save_all(rows)
    row = receipt()
    assert "quota_checked_at" not in row
    assert row["quota_remaining"] is None and row["dispatch_block_reason"] == "quota_stale"
    assert managed.claim_maintenance().purpose == "maintain"


def test_known_cycle_crossed_after_submit_does_not_decrement_the_old_snapshot(clock):
    receive(command())
    check = managed.claim_maintenance()
    reset = managed.timestamp(clock[0] + 30)
    managed.complete_validation(check, upstream.Proof("web-user", "sample@example.test", "personal", 2, reset, 5))
    work = managed.claim_generation(check.account_id, 90)
    managed.mark_submit(work)
    clock[0] += 30
    managed.generated(work)
    managed.generated(work)
    assert store._read_all()[0][managed.M]["quota_remaining"] == 2
    assert usage.finish(work) == "released"
    row = receipt()
    assert row["quota_remaining"] is None and row["successful_images_total"] == 1
    event, = row["recent_usage"]
    assert event["charge"] == "used" and "slot" not in event


def test_explicit_submit_rejection_keeps_retry_time_without_retaining_lease(clock):
    _, account_id = ready()
    work = managed.claim_generation(account_id, 1800)
    managed.mark_submit(work)
    issue = upstream.classify(429, {"error": {"code": "quota_exhausted"}}, "generate", "web_generation", "120")
    managed.record_issue(work, issue, rejected_submit=True)
    assert usage.finish(work, "worker_failed", exit_code=1) == "quota_rejected"
    row = receipt()
    event, = row["recent_usage"]
    assert (event["charge"], event["code"], row["dispatch_block_reason"]) == (
        "unused", "quota_exhausted", "quota_unknown")
    assert row["quota_remaining"] is None
    assert row["quota_recheck_not_before"] == managed.timestamp(clock[0] + 120)
    assert managed.claim_maintenance() is None
    clock[0] += 120
    assert managed.claim_maintenance() is not None


@pytest.mark.parametrize("structured", [False, True])
def test_dispatch_reselects_only_after_confirmed_quota_rejection(clock, monkeypatch, structured):
    from cgimg import http_dispatch
    from cgimg.http_api import ImageRequest
    from tests.test_http_dispatch import accounts

    _, account_id = ready()
    work = managed.claim_generation(account_id, 1800)
    calls = []

    def communicate(*_args, **_kwargs):
        managed.mark_submit(work)
        body = {"error": {"code": "quota_exhausted"}} if structured else {}
        issue = upstream.classify(429, body, "generate", "web_generation")
        managed.record_issue(work, issue, rejected_submit=structured)
        return "", ""

    worker = SimpleNamespace(returncode=1, communicate=communicate)
    monkeypatch.setattr(http_dispatch.subprocess, "Popen", lambda *_a, **_kw: worker)

    def run(identifier, payload):
        calls.append(identifier)
        if identifier == "0":
            return http_dispatch.run_managed(work, payload)
        return [{"b64_json": "replacement"}]

    dispatcher = http_dispatch.Dispatcher(1, run, lambda: accounts(2))
    payload = ImageRequest(prompt="Draw a tree")
    try:
        if structured:
            assert dispatcher.generate(payload) == [{"b64_json": "replacement"}]
            assert calls == ["0", "1"]
        else:
            with pytest.raises(RuntimeError, match="No image worker succeeded"):
                dispatcher.generate(payload)
            assert calls == ["0"]
    finally:
        dispatcher.close()
    event, = receipt()["recent_usage"]
    assert event["charge"] == ("unused" if structured else "unknown")


@pytest.mark.parametrize("retry_after", [60, 180])
def test_confirmed_rejection_survives_parent_loss_before_finish(clock, retry_after):
    _, account_id = ready()
    work = managed.claim_generation(account_id, 120)
    managed.mark_submit(work)
    issue = upstream.classify(429, {"error": {"code": "quota_exhausted"}},
                              "generate", "web_generation", str(retry_after))
    managed.record_issue(work, issue, rejected_submit=True)

    # The parent disappeared after the durable write. Recovery uses the on-disk lease.
    assert receipt()["recent_usage"] == []
    eligible_after = max(120, retry_after)
    assert receipt()["quota_recheck_not_before"] == managed.timestamp(clock[0] + eligible_after)
    clock[0] += eligible_after - 1
    assert managed.claim_maintenance() is None
    with pytest.raises(LeaseBusy):
        managed.claim_generation(account_id, 90)
    clock[0] += 1
    check = managed.claim_maintenance()
    assert check is not None and check.lease_id != work.lease_id
    event, = receipt()["recent_usage"]
    assert (event["charge"], event["code"], event["http_status"]) == ("unused", "quota_exhausted", 429)
    assert usage.finish(work, "worker_failed") == "revoked"
    managed.complete_maintenance(check, PROOF)
    managed.release(check)
    row = receipt()
    assert row["recent_usage"] == [event]
    assert row["successful_images_total"] == 0 and row["quota_remaining"] == 3


def test_refresh_preserves_verified_last_image_and_does_not_renew_its_age(clock):
    receive(command())
    check = managed.claim_maintenance()
    managed.complete_validation(check, upstream.Proof("web-user", "sample@example.test", "personal", 1, None))
    account_id = check.account_id
    checked = receipt()["quota_checked_at"]
    clock[0] += 3599
    work = managed.claim_generation(account_id, 90)
    managed.rotate(work, {"access_token": "synthetic-rotated"})
    assert receipt()["quota_checked_at"] == checked
    assert receipt()["credential_revision"] == 2
    managed.mark_submit(work)
    managed.generated(work)
    assert usage.finish(work) == "released"
    assert receipt()["quota_remaining"] == 0


@pytest.mark.parametrize("submitted,expected", [(False, "quota_stale"), (True, "quota_unknown")])
def test_rate_limit_precedes_quota_recheck_without_bypassing_backoff(clock, submitted, expected):
    receive(command())
    check = managed.claim_maintenance()
    managed.complete_validation(check, upstream.Proof("web-user", "sample@example.test", "personal", 1, None))
    checked = receipt()["quota_checked_at"]
    if not submitted:
        clock[0] += 3599
    work = managed.claim_generation(check.account_id, 600)
    if submitted:
        managed.mark_submit(work)
    else:
        clock[0] += 2
    issue = upstream.classify(429, {}, "generate", "web_generation", "120")
    managed.record_issue(work, issue)
    assert usage.finish(work, "worker_failed") == ("retained" if submitted else "released")
    row = receipt()
    assert (row["dispatch_block_reason"], row["quota_remaining"]) == ("upstream_rate_limited", None)
    assert row["quota_checked_at"] == checked
    assert row["quota_recheck_not_before"] == managed.timestamp(clock[0] + (600 if submitted else 120))
    assert store.load_dispatch_accounts() == []
    assert managed.claim_maintenance() is None
    clock[0] += 120
    assert receipt()["dispatch_block_reason"] == expected
    if submitted:
        assert managed.claim_maintenance() is None
        clock[0] += 480
    assert managed.claim_maintenance() is not None


def test_pre_submit_transient_preserves_verified_balance_while_maintenance_waits(clock):
    _, account_id = ready()
    checked = receipt()["quota_checked_at"]
    clock[0] += 1
    work = managed.claim_generation(account_id, 600)
    issue = upstream.classify(503, {}, "generate", "web_generation", None)
    managed.record_issue(work, issue)
    assert usage.finish(work, "worker_failed") == "released"
    row = receipt()
    assert (row["state"], row["quota_remaining"], row["quota_checked_at"]) == ("quota_wait", 2, checked)
    assert row["checked_at"] != checked
    assert "dispatch_block_reason" not in row
    assert store.load_dispatch_accounts() == []
    assert managed.claim_maintenance() is None


def test_legacy_validation_keeps_its_place_and_normal_maintenance_ages(clock):
    _, first_id = ready()
    another = command()
    another["credentials"] = {"access_token": "different-access", "refresh_token": "different-refresh",
                              "expected_email": "other@example.test"}
    managed.receive("auth-test", 8, another, b"d" * 32)
    with store._locked():
        rows = store._read_all()
        rows[1][managed.M].pop("validation_requested_at")
        store._save_all(rows)
    clock[0] += 6 * 3600 + 301
    newer = command()
    newer["credentials"] = {"access_token": "new-access", "refresh_token": "new-refresh",
                            "expected_email": "new@example.test"}
    managed.receive("auth-test", 9, newer, b"d" * 32)
    validate = managed.claim_maintenance()
    assert validate.purpose == "validate" and validate.operation_id == another["operation_id"]
    maintain = managed.claim_maintenance()
    assert (maintain.purpose, maintain.account_id) == ("maintain", first_id)


def test_verified_zero_with_elapsed_reset_uses_unknown_reset_backoff(clock):
    receive(command())
    check = managed.claim_maintenance()
    reset = managed.timestamp(clock[0] - 1)
    managed.complete_validation(check, upstream.Proof("web-user", "sample@example.test", "personal", 0, reset))
    assert receipt()["dispatch_block_reason"] == "quota_zero"
    assert receipt()["quota_recheck_not_before"] == managed.timestamp(clock[0] + 3600)
    clock[0] += 60
    assert managed.claim_maintenance() is None


@pytest.mark.parametrize("replace_before_rejection", [False, True])
def test_generation_retry_after_survives_management_replacement(clock, replace_before_rejection):
    _, account_id = ready()
    work = managed.claim_generation(account_id, 1800)
    managed.mark_submit(work)
    replacement = command(2, reason="reauthorize")
    if replace_before_rejection:
        assert receive(replacement)[1]["state"] == "draining"
    issue = upstream.classify(429, {"error": {"code": "quota_exhausted"}}, "generate", "web_generation", "120")
    managed.record_issue(work, issue, rejected_submit=True)
    assert usage.finish(work, "worker_failed", exit_code=1) == (
        "released" if replace_before_rejection else "quota_rejected")
    if not replace_before_rejection:
        receive(replacement)
    row = receipt()
    assert row["state"] == "pending_validation"
    assert row["next_check_at"] == managed.timestamp(clock[0] + 120)
    assert managed.claim_maintenance() is None
    clock[0] += 120
    validation = managed.claim_maintenance()
    assert validation.purpose == "validate" and validation.operation_id == replacement["operation_id"]


def test_poll_cooldown_survives_recheck_and_only_a_delivered_trial_clears_it(clock):
    from cgimg import http_diagnostics as diag
    from cgimg.http_leases import claim_account, release_account

    _, account_id = ready()

    def fail(stage, tool_invoked, *, expect_cooldown=False):
        work = managed.claim_generation(account_id, 30)
        managed.mark_submit(work)
        work.upstream_evidence = {"tool_invoked": tool_invoked}
        diag.capture(work, None, stage=stage, code="upstream_timeout")
        assert usage.finish(work, "worker_failed", exit_code=1) == "retained"
        row = receipt()
        assert row["recent_usage"][-1]["charge"] == "unknown"
        if expect_cooldown:
            assert row["state"] == "quota_wait" and row["quota_remaining"] is None
            assert row["dispatch_block_reason"] == "quota_unknown"
            assert usage._epoch(row["cooldown_until"]) > clock[0]
        clock[0] += 31
        check = managed.claim_maintenance()
        managed.complete_maintenance(check, PROOF)
        managed.release(check)

    fail("download", True)
    fail("poll", False)
    fail("poll", True)
    assert "cooldown_until" not in receipt()
    fail("poll", True, expect_cooldown=True)
    row = receipt()
    assert row["dispatch_block_reason"] == "image_poll_cooldown"
    assert row["state"] == "ready" and row["quota_remaining"] == 3
    with store._locked():
        rows = store._read_all()
        rows.append({store.ID_FIELD: "old-alias", "user_id": "web-user", "access_token": "old-access"})
        store._save_all(rows)
    assert store.load_dispatch_accounts() == []
    with pytest.raises(LeaseBusy):
        managed.claim_generation(account_id, 30)
    with pytest.raises(LeaseBusy):
        claim_account("old-alias", 30)

    clock[0] = usage._epoch(row["cooldown_until"])
    assert [a[store.ID_FIELD] for a in store.load_dispatch_accounts()] == [account_id]
    with pytest.raises(LeaseBusy):
        claim_account("old-alias", 30)
    fail("poll", True, expect_cooldown=True)
    retrial = receipt()
    assert retrial["dispatch_block_reason"] == "image_poll_cooldown"
    assert usage._epoch(retrial["cooldown_until"]) > clock[0]
    clock[0] = usage._epoch(retrial["cooldown_until"])
    trial = managed.claim_generation(account_id, 30)
    assert receipt()["dispatch_block_reason"] == "generation_lease"
    with pytest.raises(LeaseBusy):
        managed.claim_generation(account_id, 30)
    managed.mark_submit(trial)
    managed.generated(trial)
    assert usage.finish(trial) == "released"
    assert "cooldown_until" not in receipt()
    assert receipt()["recent_usage"][-1]["outcome"] == "success"
    release_account("old-alias", claim_account("old-alias", 30))
    fail("poll", True)
    assert "cooldown_until" not in receipt()


def test_receipt_and_claim_share_an_active_legacy_alias(clock):
    _, account_id = ready()
    with store._locked():
        rows = store._read_all()
        rows.append({store.ID_FIELD: "old-alias", "user_id": "web-user", "access_token": "old-access"})
        store._save_all(rows)
    from cgimg.http_leases import claim_account, release_account

    lease = claim_account("old-alias", 30_000)
    assert receipt()["dispatch_block_reason"] == "generation_lease"
    assert receipt()["quota_recheck_not_before"] == managed.timestamp(clock[0] + 30_000)
    with pytest.raises(LeaseBusy):
        managed.claim_generation(account_id, 90)
    release_account("old-alias", lease)
    assert "dispatch_block_reason" not in receipt()
    assert managed.claim_generation(account_id, 90)


def test_staggered_overdue_rechecks_keep_the_single_worker_start_budget(clock, monkeypatch):
    _, account_id = ready()
    with store._locked():
        rows = store._read_all()
        template = rows[0]
        for i in range(150):
            original = template[managed.M]
            # A worker resumes after a pause. Regular maintenance deadlines span six hours.
            due = managed.timestamp(clock[0] - 144 * i)
            m = dict(original, account_id=i + 1, email=f"account-{i}@example.test",
                     web_user_id=f"user-{i}", next_check_at=due)
            rows.append({store.ID_FIELD: f"due-{i}", managed.M: m, "user_id": m["web_user_id"],
                         "email": m["email"], "access_token": f"access-{i}", "refresh_token": f"refresh-{i}"})
        store._save_all(rows[1:])  # Keep only the distinct synthetic rows.
    starts = []
    stop_at = clock[0] + 3 * 3600
    maintenance = http_maintenance.Maintenance()
    monkeypatch.setattr(http_maintenance.time, "monotonic", lambda: clock[0])

    def wait(seconds):
        clock[0] += seconds
        return len(starts) == 150 or clock[0] >= stop_at

    def run(work, *, timeout):
        assert timeout == 210 and work.account_id != account_id
        starts.append((clock[0], work.account_id))
        row, m = managed.snapshot(work)
        proof = upstream.Proof(row["user_id"], row["email"], m["workspace_id"], 2, None)
        managed.complete_maintenance(work, proof)
        managed.release(work)

    maintenance.stop_event = SimpleNamespace(wait=wait, is_set=lambda: False)
    monkeypatch.setattr(http_maintenance.http_dispatch, "run_managed", run)
    maintenance._run()
    assert [account for _, account in starts] == [f"due-{i}" for i in reversed(range(150))]
    assert all(next_at - at == 60 for (at, _), (next_at, _) in zip(starts, starts[1:]))
