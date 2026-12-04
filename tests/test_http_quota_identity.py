"""Missing quota must not hide a different authenticated account identity."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cgimg import http_accounts as store, http_managed as managed, http_upstream as upstream
from tests.test_http_managed import command, ready, receipt, receive
from tests.test_http_quota_recheck import FREE, ME, clock


@pytest.mark.parametrize("phase,field", [
    ("initial", "email"),
    ("candidate", "id"), ("candidate", "email"), ("candidate", "workspace"),
    ("maintain", "id"), ("maintain", "email"), ("maintain", "workspace"),
])
def test_inspect_rejects_valid_but_different_identity_before_quota_recheck(clock, monkeypatch, phase, field):
    if phase == "initial":
        receive(command())
    else:
        ready()
        if phase == "candidate":
            receive(command(2, reason="reauthorize"))
        else:
            clock[0] = datetime.fromisoformat(receipt()["next_check_at"]).timestamp()
    work = managed.claim_maintenance()
    me, account = ME.copy(), FREE.copy()
    if field == "workspace":
        account["account_id"] = "other-personal"
    else:
        me[field] = "other@example.test" if field == "email" else "other-web-user"
    closed = []
    get_account = Mock(return_value=account) if field == "workspace" else Mock(
        side_effect=upstream.classify(401, {}, "plan", "web_accounts"))
    get_quota = Mock(side_effect=TimeoutError("must not request quota after identity conflict"))
    backend = SimpleNamespace(_get_me=lambda: me, _get_default_account=get_account,
                              _get_conversation_init=get_quota,
                              close=lambda: closed.append(True))
    monkeypatch.setattr(upstream, "_new_backend", lambda *_: backend)

    upstream.perform_maintenance(work)

    row = receipt()
    assert row["state"] == "review_required" and row["next_check_at"] is None
    assert row["observation"]["kind"] == "identity_conflict"
    assert row["observation"]["code"] == "identity_mismatch"
    assert row["observation"]["observed_web_user_id"] == me["id"]
    assert "pending" not in store._read_all()[0][managed.M]
    assert store.load_dispatch_accounts() == [] and managed.claim_maintenance() is None
    assert get_account.call_count == (1 if field == "workspace" else 0)
    get_quota.assert_not_called()
    assert closed == [True]


@pytest.mark.parametrize("phase", ["initial", "candidate", "maintain"])
def test_inspect_rechecks_missing_quota_for_the_same_bound_identity(clock, monkeypatch, phase):
    if phase == "initial":
        receive(command())
    else:
        ready()
        if phase == "candidate":
            receive(command(2, reason="reauthorize"))
        else:
            clock[0] = datetime.fromisoformat(receipt()["next_check_at"]).timestamp()
    work = managed.claim_maintenance()
    backend = SimpleNamespace(_get_me=lambda: ME | {"email": " SAMPLE@example.test "},
                              _get_default_account=lambda: FREE,
                              _get_conversation_init=lambda: {"limits_progress": []}, close=lambda: None)
    monkeypatch.setattr(upstream, "_new_backend", lambda *_: backend)

    upstream.perform_maintenance(work)

    row = receipt()
    assert row["state"] == ("quota_wait" if phase == "maintain" else "pending_validation")
    assert row["next_check_at"] == managed.timestamp(clock[0] + 60)
    assert row["observation"]["kind"] == "transient" and row["observation"]["code"] == "quota_unknown"
    assert managed.claim_maintenance() is None and store.load_dispatch_accounts() == []


@pytest.mark.parametrize("field", ["id", "workspace"])
def test_different_identity_cannot_be_classified_as_a_paid_plan(field):
    me = ME | ({"id": "other-web-user"} if field == "id" else {})
    account = FREE | {"plan_type": "plus"}
    if field == "workspace":
        account["account_id"] = "other-workspace"
    with pytest.raises(managed.UpstreamIssue) as raised:
        upstream.parse_proof(me, account, {}, expected_identity={
            "email": ME["email"], "user_id": ME["id"], "workspace_id": FREE["account_id"]})
    assert raised.value.kind == "identity_conflict" and raised.value.code == "identity_mismatch"
    assert raised.value.observed_user == me["id"]
