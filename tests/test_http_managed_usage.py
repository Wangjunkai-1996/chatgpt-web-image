"""Account usage receipts from actual managed dispatch, using a local fake worker."""
import json
import subprocess
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from cgimg import http_managed as managed, http_managed_usage as usage
from cgimg import http_accounts as store, http_upstream as upstream


@pytest.fixture
def account(monkeypatch, tmp_path):
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path))
    cmd = {"expected_target_instance": "image", "operation_id": str(uuid4()), "managed_revision": 1,
           "desired_state": "active", "reason": "enroll", "permanent": False,
           "credentials": {"expected_email": "sample@example.test", "access_token": "secret-token",
                           "refresh_token": "secret-refresh"}}
    managed.receive("auth", 7, cmd, b"k" * 32)
    work = managed.claim_maintenance()
    reset = managed.timestamp(time.time() + 600)
    managed.complete_validation(work, upstream.Proof("user", "sample@example.test", "personal", 2, reset, 5))
    return work.account_id


def latest():
    return managed.query("auth", 7)["row"]


def run(account, monkeypatch, outcome):
    from cgimg import http_dispatch as dispatch
    work = managed.claim_generation(account, 30)

    class Worker:
        returncode = 0

        def communicate(self, *_args, **kwargs):
            if outcome == "timeout" and kwargs:
                managed.mark_submit(work)
                raise subprocess.TimeoutExpired("worker", 3)
            if outcome == "issue":
                managed.record_issue(work, upstream.classify(401, {}, "refresh", "web_oauth_refresh"))
                self.returncode = 1
            if outcome == "success":
                managed.mark_submit(work)
                managed.generated(work)
            if outcome.startswith("upscale_"):
                if outcome != "upscale_preflight":
                    managed.mark_submit(work)
                if outcome == "upscale_debited":
                    managed.generated(work)
                    managed.generated(work)
                self.returncode = 1
                return "upscale_failed", ""
            if outcome == "invalid":
                self.returncode = 1
                return "invalid_image", ""
            if outcome in {"submitted_empty", "submitted_blank_image", "submitted_bad_json", "submitted_failure"}:
                managed.mark_submit(work)
                self.returncode = int(outcome == "submitted_failure")
                if outcome == "submitted_bad_json":
                    return '{"data":', ""
                if outcome == "submitted_blank_image":
                    return '{"data":[{"b64_json":""}]}', ""
            return json.dumps({"data": [{"b64_json": "synthetic"}] if outcome == "success" else []}), ""

        def kill(self):
            self.returncode = -9

    monkeypatch.setattr(dispatch.subprocess, "Popen", lambda *_a, **_k: Worker())
    if outcome == "success":
        assert dispatch.run_managed(work) == [{"b64_json": "synthetic"}]
    else:
        with pytest.raises((RuntimeError, ValueError)):
            dispatch.run_managed(work)
    usage.finish(work, "worker_failed")  # A replay or the late worker cannot double-count.
    return latest()


def test_retry_uses_same_slot_and_success_survives_history_limit(account, monkeypatch):
    assert latest()["last_used_at"] is None
    assert latest()["successful_images_total"] == 0
    first = run(account, monkeypatch, "empty")["recent_usage"][0]
    assert (first["charge"], first["slot"], first["code"]) == ("unused", 4, "no_image")
    row = run(account, monkeypatch, "success")
    assert row["recent_usage"][0] == first
    assert row["recent_usage"][1]["slot"] == 4 and row["quota_remaining"] == 1
    for _ in range(usage.HISTORY_LIMIT):
        row = run(account, monkeypatch, "invalid")
    assert row["cycle_success_ranges"] == [[4, 4]]
    assert len(row["recent_usage"]) == usage.HISTORY_LIMIT
    assert all(e["slot"] == 5 and e["code"] == "invalid_image" for e in row["recent_usage"])
    assert row["last_used_at"] == row["recent_usage"][-1]["at"]
    assert row["successful_images_total"] == 1


@pytest.mark.parametrize("outcome,code,charge", [("timeout", "worker_timeout", "unknown"),
                                               ("issue", "invalid_client", "unused")])
def test_error_is_local_to_work_and_charge_needs_evidence(account, monkeypatch, outcome, code, charge):
    row = run(account, monkeypatch, outcome)
    event, = row["recent_usage"]
    assert (event["outcome"], event["charge"], event["code"]) == ("failure", charge, code)
    assert ("slot" in event) == (charge == "unused")
    assert event.get("http_status") == (401 if outcome == "issue" else None)
    assert "secret-" not in json.dumps(row)
    if outcome == "timeout":
        assert (row["state"], row["quota_remaining"]) == ("quota_wait", None)
        assert managed.claim_maintenance() is None  # Preserve the submitted request's live lease.
        with store._locked():
            rows = store._read_all()
            rows[0][managed.L]["expires"] = 0
            store._save_all(rows)
        assert store.load_dispatch_accounts() == []
        with pytest.raises(RuntimeError, match="unavailable"):
            managed.claim_generation(account, 30)
        check = managed.claim_maintenance()
        managed.complete_maintenance(check, upstream.Proof("user", "sample@example.test", "personal", 0,
                                                           row["quota_reset_at"], 5))
        managed.release(check)
        assert (latest()["state"], latest()["quota_remaining"]) == ("quota_wait", 0)
        assert latest()["recent_usage"] == row["recent_usage"]
        assert store.load_dispatch_accounts() == []


def test_expired_lease_replacement_and_cycle_change(account, monkeypatch):
    expired_at = int(time.time() - 10)
    orphan = managed.claim_generation(account, 30)
    managed.mark_submit(orphan)
    with store._locked():
        rows = store._read_all()
        rows[0][managed.L]["expires"] = expired_at
        store._save_all(rows)
    assert store.load_dispatch_accounts() == []
    with pytest.raises(RuntimeError, match="unavailable"):
        managed.claim_generation(account, 30)
    check = managed.claim_maintenance()
    after = latest()
    assert usage._epoch(after["recent_usage"][0]["at"]) == expired_at
    assert [(e["charge"], e.get("slot")) for e in after["recent_usage"]] == [("unknown", None)]
    managed.complete_maintenance(check, upstream.Proof("user", "sample@example.test", "personal", 5,
                                managed.timestamp(time.time() + 900), 5))
    managed.release(check)
    assert latest()["last_used_at"] == after["last_used_at"]
    new_cycle = run(account, monkeypatch, "success")
    assert new_cycle["cycle_success_ranges"] == [[1, 1]]
    assert new_cycle["successful_images_total"] == 1


def test_legacy_uncertain_balance_is_rechecked_and_respects_backoff(account, monkeypatch):
    row = run(account, monkeypatch, "submitted_failure")
    with store._locked():
        rows = store._read_all()
        rows[0][managed.L]["expires"] = 0
        rows[0][managed.M].update(state="ready", next_check_at=managed.timestamp(time.time() + 3600))
        store._save_all(rows)
    assert (latest()["state"], latest()["quota_remaining"]) == ("quota_wait", None)
    assert store.load_dispatch_accounts() == []
    with pytest.raises(RuntimeError, match="unavailable"):
        managed.claim_generation(account, 30)
    check = managed.claim_maintenance()
    assert latest()["usage_revision"] > row["usage_revision"]
    managed.record_issue(check, upstream.classify(429, {}, "quota", "web_conversation_init", "600"))
    managed.release(check)
    assert managed.claim_maintenance() is None
    assert store.load_dispatch_accounts() == []


@pytest.mark.parametrize("outcome,code", [
    ("submitted_empty", "no_image"), ("submitted_blank_image", "no_image"),
    ("submitted_bad_json", "worker_protocol_error"), ("submitted_failure", "worker_failed"),
])
def test_submitted_failure_keeps_lease_and_settles_once(account, monkeypatch, outcome, code):
    row = run(account, monkeypatch, outcome)
    event, = row["recent_usage"]
    assert (event["charge"], event["diagnostic"]["code"], row["quota_remaining"]) == ("unknown", code, None)
    assert row["successful_images_total"] == 0
    with pytest.raises(RuntimeError, match="unavailable"):
        managed.claim_generation(account, 30)


def test_failed_settlement_remains_claimed_until_recovery(account, monkeypatch):
    from cgimg import http_dispatch

    work = managed.claim_generation(account, 30)

    def failed_start(*args, **kwargs):
        raise FileNotFoundError("worker unavailable")

    def failed_save(rows):
        raise OSError("account storage unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(http_dispatch.subprocess, "Popen", failed_start)
        patch.setattr(store, "_save_all", failed_save)
        with pytest.raises(OSError):
            http_dispatch.run_managed(work)
    assert latest()["recent_usage"] == []
    with pytest.raises(RuntimeError, match="unavailable"):
        managed.claim_generation(account, 30)
    usage.finish(work, "worker_start_failed")
    next_work = managed.claim_generation(account, 30)
    usage.finish(work, "worker_start_failed")
    assert managed.can_finish(next_work)
    assert [event["charge"] for event in latest()["recent_usage"]] == ["unused"]


def test_legacy_records_and_explicit_total(account):
    with store._locked():
        rows = store._read_all()
        for key in usage.receipt(rows[0][managed.M]):
            rows[0][managed.M].pop(key, None)
        store._save_all(rows)
    assert latest()["quota_total"] is None and latest()["recent_usage"] == []
    me = {"id": "user", "email": "sample@example.test"}
    free = {"plan_type": "free", "account_id": "personal"}
    entry = {"feature_name": "image_gen", "remaining": 2}
    for additions, expected in [({}, None), ({"total": 1}, None), ({"total": True}, None), ({"total": 5}, 5)]:
        assert upstream.parse_proof(me, free, {"limits_progress": [entry | additions]}).total == expected


def test_revoke_settles_once_and_late_result_cannot_come_back(account):
    work = managed.claim_generation(account, 30)
    managed.mark_submit(work)
    revoke = {"expected_target_instance": "image", "operation_id": str(uuid4()), "managed_revision": 2,
              "desired_state": "paused", "reason": "operator_pause", "permanent": False}
    managed.receive("auth", 7, revoke, b"k" * 32)
    with pytest.raises(RuntimeError, match="revoked"):
        usage.finish(work)
    assert [(e["code"], e["charge"]) for e in latest()["recent_usage"]] == [("lease_revoked", "unknown")]
    assert managed.receive("auth", 7, revoke, b"k" * 32)[1] == latest()


def test_same_cycle_missing_total_preserves_verified_quota(account, monkeypatch):
    row = run(account, monkeypatch, "success")
    with store._locked():
        rows = store._read_all()
        rows[0][managed.M]["next_check_at"] = None
        store._save_all(rows)
    check = managed.claim_maintenance()
    managed.complete_maintenance(check, upstream.Proof("user", "sample@example.test", "personal", 1,
                                                       row["quota_reset_at"]))
    managed.release(check)
    same = latest()
    assert same["quota_total"] == 5 and same["recent_usage"] == row["recent_usage"]
    assert same["cycle_success_ranges"] == [[4, 4]] and same["usage_revision"] > row["usage_revision"]
    assert run(account, monkeypatch, "success")["cycle_success_ranges"] == [[4, 5]]
    for remaining, reset in ((3, None), (3, managed.timestamp(time.time() + 1800)),
                             (6, same["quota_reset_at"])):
        m = dict(same)
        usage.observe_quota(m, remaining, reset, None)
        assert m["quota_total"] is None and m["cycle_success_ranges"] == []


@pytest.mark.parametrize("mode,charge,remaining", [("upscale_preflight", "unused", 2),
                         ("upscale_submitted", "unknown", None), ("upscale_debited", "used", 1)])
def test_local_upscale_error_only_claims_observed_charge(account, monkeypatch, mode, charge, remaining):
    row = run(account, monkeypatch, mode)
    event, = row["recent_usage"]
    assert (event["code"], event["outcome"], event["charge"]) == ("upscale_failed", "failure", charge)
    assert ("slot" in event) == (charge != "unknown")
    assert row["quota_remaining"] == remaining and row["cycle_success_ranges"] == []
    assert row["successful_images_total"] == 0


def test_real_worker_sends_private_failure_evidence_to_parent(account, caplog):
    from cgimg import http_dispatch

    work = managed.claim_generation(account, 30)
    payload = SimpleNamespace(model_dump_json=lambda **_: '{"prompt":"private-prompt", BROKEN}')
    with pytest.raises(RuntimeError, match="Managed worker failed"):
        http_dispatch.run_managed(work, payload, timeout=15)

    event, = latest()["recent_usage"]
    entry, = [json.loads(r.getMessage()) for r in caplog.records if r.name == "cgimg.http_diagnostics"]
    assert entry["id"] == event["diagnostic"]["id"]
    assert event["charge"] == "unused" and event["diagnostic"]["code"] == "worker_protocol_error"
    assert entry["exception"] == "JSONDecodeError" and entry["exit_code"] == 1
    assert any(file == "http_worker.py" and func == "_generate" for file, func, _ in entry["frames"])
    for private in ("private-prompt", "BROKEN", "secret-token", work.lease_id):
        assert private not in caplog.text and private not in json.dumps(event)
