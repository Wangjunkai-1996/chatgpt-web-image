"""Durable, pre-submission authentication evidence and redacted correlation."""
from dataclasses import replace
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from cgimg import http_accounts as store, http_diagnostics as diag, http_managed as managed
from cgimg import http_managed_usage as usage, http_upstream as upstream
from tests.test_http_managed_usage import account, latest  # noqa: F401

CORRELATION = "70f719c3-f06d-4f60-b06d-4f69c9c670fc"


def reject(work, path="/backend-api/files", *, status=401, code="token_revoked"):
    token = managed.snapshot(work)[0]["access_token"]
    response = SimpleNamespace(status_code=status, headers={},
                               text=json.dumps({"error": {"code": code}}), close=lambda: None)
    session = SimpleNamespace(headers={"Authorization": "Bearer " + token},
                              request=lambda *_a, **_kw: response)
    backend = SimpleNamespace(session=session, access_token=token, _stream_picture_conversation=iter)
    upstream.install_hooks(backend, work)
    with pytest.raises(managed.UpstreamIssue):
        session.request("POST", "https://chatgpt.com" + path)


@pytest.mark.parametrize("path", ["/backend-api/files", "/backend-api/files/reference/uploaded",
                                  "/backend-api/f/conversation/prepare"])
@pytest.mark.parametrize("code", ["token_revoked", "upstream_401"])
def test_trusted_auth_rejection_is_settled_before_reselection(account, path, code):
    work = managed.claim_generation(account, 90)
    reject(work, path, code=code)
    assert usage.finish(work, "worker_failed", exit_code=1) == "auth_rejected"
    event, = latest()["recent_usage"]
    assert (event["charge"], event["code"], event["http_status"]) == ("unused", code, 401)
    assert latest()["quota_remaining"] == 2 and latest()["successful_images_total"] == 0
    assert latest()["state"] == "reauth_required" and managed.L not in store._read_all()[0]
    assert usage.finish(work, "worker_failed", exit_code=1) == "revoked"
    assert len(latest()["recent_usage"]) == 1


def test_rotated_child_credentials_do_not_invalidate_current_auth_evidence(account):
    parent = managed.claim_generation(account, 90)
    child = replace(parent)
    managed.rotate(child, {"access_token": "rotated-access", "refresh_token": "rotated-refresh"})
    assert parent.credential_revision < child.credential_revision
    reject(child)
    assert usage.finish(parent, "worker_failed", exit_code=1) == "auth_rejected"


@pytest.mark.parametrize("expires", [None, True, float("inf"), float("nan")])
def test_busy_but_malformed_deadline_is_not_positive_evidence(account, expires):
    work = managed.claim_generation(account, 90)
    reject(work)
    with store._locked():
        rows = store._read_all()
        rows[0][managed.L]["expires"] = expires
        store._save_all(rows)
    assert usage.finish(work, "worker_failed", exit_code=1) != "auth_rejected"


@pytest.mark.parametrize("change", [
    "expired", "submitted", "debited", "wrong_purpose", "observation_missing", "observation_credential",
    "observation_managed", "observation_time", "observation_endpoint", "observation_code", "error_missing",
    "parent_accepted", "parent_operation", "parent_active", "parent_lease", "worker_timeout",
    "worker_signal", "protocol_error", "exit_zero",
])
def test_incomplete_or_stale_evidence_never_allows_reselection(account, change):
    work = managed.claim_generation(account, 90)
    if change == "submitted":
        managed.mark_submit(work)
    reject(work)
    if change == "parent_accepted":
        work.accepted_revision += 1
    elif change == "parent_operation":
        work.operation_id = str(uuid4())
    elif change == "parent_active":
        work.active_revision += 1
    elif change == "parent_lease":
        work.lease_id = uuid4().hex
    else:
        with store._locked():
            rows = store._read_all()
            m, lease = rows[0][managed.M], rows[0][managed.L]
            if change == "expired":
                lease["expires"] = 0
            elif change == "debited":
                lease["usage_debited"] = True
            elif change == "wrong_purpose":
                lease["purpose"] = "maintain"
            elif change == "observation_missing":
                m["observation"] = None
            elif change == "observation_credential":
                m["observation"]["credential_revision"] += 1
            elif change == "observation_managed":
                m["observation"]["managed_revision"] += 1
            elif change == "observation_time":
                m["observation"]["checked_at"] = managed.timestamp(0)
            elif change == "observation_endpoint":
                m["observation"]["source_endpoint"] = "web_poll"
            elif change == "observation_code":
                m["observation"]["code"] = "upstream_401"
            elif change == "error_missing":
                del lease["usage_error"]
            store._save_all(rows)
    code = {"worker_timeout": "worker_timeout", "worker_signal": "worker_interrupted",
            "protocol_error": "worker_protocol_error"}.get(change, "worker_failed")
    exit_code = {"worker_timeout": -9, "worker_signal": -15, "exit_zero": 0}.get(change, 1)
    assert usage.finish(work, code, exit_code=exit_code) != "auth_rejected"


@pytest.mark.parametrize("path,status,code", [
    ("/backend-api/f/conversation", 401, "token_revoked"),
    ("/backend-api/conversation/task", 401, "token_revoked"),
    ("/backend-api/files", 403, "token_revoked"),
    ("/backend-api/files", 403, "upstream_403"),
])
def test_submitted_poll_and_forbidden_responses_are_not_reselected(account, path, status, code):
    work = managed.claim_generation(account, 90)
    reject(work, path, status=status, code=code)
    assert usage.finish(work, "worker_failed", exit_code=1) != "auth_rejected"


@pytest.mark.parametrize("state,permanent", [("paused", False), ("removed", True)])
def test_revocation_removes_positive_evidence(account, state, permanent):
    work = managed.claim_generation(account, 90)
    reject(work)
    managed.receive("auth", 7, {
        "expected_target_instance": "image", "operation_id": str(uuid4()), "managed_revision": 2,
        "desired_state": state, "reason": "official_terminal" if permanent else "operator_pause",
        "permanent": permanent,
    }, b"k" * 32)
    assert usage.finish(work, "worker_failed", exit_code=1) == "revoked"


def test_terminal_issue_keeps_correlation_but_cannot_authorize_reselection(account):
    work = managed.claim_generation(account, 90)
    work.sub2api_request_id = CORRELATION
    reject(work, "/backend-api/me", code="account_deactivated")
    assert latest()["state"] == "removed" and latest()["terminal_blocked"]
    assert usage.finish(work, "worker_failed", exit_code=1) == "revoked"
    event, = latest()["recent_usage"]
    assert event["sub2api_request_id"] == CORRELATION and event["code"] == "account_deactivated"


def test_auth_reselection_requires_successful_persistence(account, monkeypatch):
    work = managed.claim_generation(account, 90)
    reject(work)

    def unavailable(_rows):
        raise OSError("synthetic store unavailable")

    monkeypatch.setattr(store, "_save_all", unavailable)
    with pytest.raises(OSError):
        usage.finish(work, "worker_failed", exit_code=1)
    assert latest()["recent_usage"] == []
    assert store._read_all()[0][managed.L]["usage_pending"]


@pytest.mark.parametrize("success", [False, True])
def test_success_and_failure_receipts_retain_only_valid_request_ids(account, caplog, success):
    work = managed.claim_generation(account, 90)
    work.sub2api_request_id = CORRELATION.upper()
    work.image_route, work.image_format, work.image_upscale = "edit", "png", "disabled"
    work.image_outcome = "success" if success else "worker_failed"
    with caplog.at_level("INFO", logger="uvicorn.error"), diag.channel(work):
        if success:
            managed.mark_submit(work)
            managed.generated(work)
        else:
            reject(work)
        usage.finish(work, None if success else "worker_failed", exit_code=0 if success else 1)
    event, = latest()["recent_usage"]
    assert event["sub2api_request_id"] == CORRELATION
    logs = [json.loads(record.getMessage()) for record in caplog.records]
    assert all(record["sub2api_request_id"] == CORRELATION for record in logs)
    if not success:
        assert logs[0]["id"] == event["diagnostic"]["id"]
    assert "secret-" not in json.dumps(event)


@pytest.mark.parametrize("correlation", [None, "private-token", CORRELATION + "\nprivate", 42])
def test_invalid_optional_correlation_is_never_persisted_or_exposed(account, correlation):
    work = managed.claim_generation(account, 90)
    work.sub2api_request_id = correlation
    usage.finish(work, "worker_start_failed")
    event, = latest()["recent_usage"]
    assert "sub2api_request_id" not in event
    m = store._read_all()[0][managed.M]
    assert "sub2api_request_id" not in m["recent_usage"][0]
    m["recent_usage"][0]["sub2api_request_id"] = correlation
    assert "sub2api_request_id" not in usage.receipt(m)["recent_usage"][0]
