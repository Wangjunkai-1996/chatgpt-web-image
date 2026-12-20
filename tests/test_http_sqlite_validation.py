"""Exercise pending SQLite managed bindings with synthetic proofs and an isolated worker."""
from dataclasses import replace
import time

import pytest

from cgimg import http_sqlite_maintenance_process as runner
from cgimg.http_accounts import ID_FIELD, account_aliases
from cgimg.http_managed_schema import M, _binding_aliases
from cgimg.http_sqlite_admin import receive
from cgimg.http_sqlite_generation import claim_generation
from cgimg.http_sqlite_ledger import LedgerUnavailable
from cgimg.http_sqlite_maintenance import (
    claim_quota_recheck, complete_quota_recheck, fail_quota_recheck, read_quota_recheck, release_quota_recheck,
)
from tests.test_http_managed import DIGEST, command
from tests.test_http_sqlite_maintenance import _proof
from tests.test_http_sqlite_maintenance_process import _FAKE_UPSTREAM, _python, runtime, stores
from tests.test_http_sqlite_usage import scenario


def _pending(ledger, now, *, replace_existing=False):
    revision = 2 if replace_existing else 1
    body = command(revision, reason="reauthorize" if replace_existing else "enroll")
    body["credentials"] = {"expected_email": " Synthetic@example.test ",
                           "access_token": "fixture-candidate-access", "refresh_token": "fixture-candidate-refresh"}
    status, receipt = receive(ledger, "source", 7, body, DIGEST, clock=lambda: now)
    assert (status, receipt["state"]) == (202, "pending_validation")
    return body["credentials"]


@pytest.mark.parametrize("replace_existing", [False, True])
def test_activates_pending_revision_and_replaces_credential_aliases(scenario, replace_existing):
    ledger, row, now = scenario
    if replace_existing:
        ledger.insert_account(row)
    credentials = _pending(ledger, now, replace_existing=replace_existing)
    lease = claim_quota_recheck(ledger, clock=lambda: now + 1)
    account_id = lease.account_id
    assert claim_generation(ledger, account_id, now + 100, clock=lambda: now + 2) is None
    assert read_quota_recheck(ledger, lease, clock=lambda: now + 2) == (
        credentials["access_token"], {"email": credentials["expected_email"],
                                      "user_id": row[M]["web_user_id"] if replace_existing else None,
                                      "workspace_id": row[M]["workspace_id"] if replace_existing else None},
        now + 241)
    locked = account_aliases({**credentials, "email": credentials["expected_email"]})
    locked |= _binding_aliases(ledger.get_account(account_id))
    with ledger._transaction() as db:
        assert {alias for alias, in db.execute("SELECT alias FROM held_aliases")} == locked
    assert not complete_quota_recheck(ledger, lease, _proof(now), worker_exited=False, clock=lambda: now + 3)
    assert complete_quota_recheck(ledger, lease, _proof(now), worker_exited=True, clock=lambda: now + 3)
    updated = ledger.get_account(account_id)
    assert updated["access_token"] == credentials["access_token"]
    managed = updated[M]
    assert managed["state"] == "ready" and "pending" not in managed
    assert managed["active_revision"] == managed["accepted_revision"] == managed["credential_revision"] == (
        2 if replace_existing else 1)
    assert managed["quota_remaining"] == 2
    with ledger._transaction() as db:
        assert db.execute("SELECT * FROM held_aliases").fetchall() == []
        assert {alias for alias, in db.execute("SELECT alias FROM aliases")} == _binding_aliases(updated)
    assert claim_generation(ledger, account_id, now + 100, clock=lambda: now + 4)


def test_held_candidate_alias_skips_validation_until_released(scenario):
    ledger, row, now = scenario
    credentials = _pending(ledger, now)
    account_id = "legacy"
    ledger.insert_account({ID_FIELD: account_id, "user_id": "legacy-id", "access_token": credentials["access_token"]})
    legacy = ledger.reserve_identity(account_id)
    row[M].update(source_instance="other-source", email="other@example.test", web_user_id="other-id")
    row.update(email="other@example.test", user_id="other-id")
    ledger.insert_account(row)
    maintenance = claim_quota_recheck(ledger, clock=lambda: now + 61)
    assert maintenance.account_id == row[ID_FIELD]
    assert release_quota_recheck(ledger, maintenance, worker_exited=True)
    assert ledger.release_reservation(account_id, legacy)
    validation = claim_quota_recheck(ledger, clock=lambda: now + 62)
    assert validation.account_id != row[ID_FIELD]


@pytest.mark.parametrize("replace_existing", [False, True])
def test_pending_proof_cannot_take_other_identity_or_change_workspace(scenario, replace_existing):
    ledger, row, now = scenario
    if replace_existing:
        ledger.insert_account(row)
    _pending(ledger, now, replace_existing=replace_existing)
    lease = claim_quota_recheck(ledger, clock=lambda: now + 1)
    proof = _proof(now)
    if replace_existing:
        proof = replace(proof, workspace_id="other-workspace")
    else:
        ledger.insert_account({ID_FIELD: "legacy", "user_id": proof.user_id, "access_token": "legacy-token"})
    before = ledger.get_account(lease.account_id)
    assert complete_quota_recheck(ledger, lease, proof, worker_exited=True, clock=lambda: now + 2)
    updated = ledger.get_account(lease.account_id)
    assert updated.get("access_token") == before.get("access_token")
    managed = updated[M]
    assert managed["state"] == "review_required" and "pending" not in managed
    assert managed["observation"]["managed_revision"] == (2 if replace_existing else 1)
    assert managed["observation"]["code"] == "identity_mismatch"


def test_pending_validation_retries_after_confirmed_failure(scenario):
    ledger, _, now = scenario
    credentials = _pending(ledger, now)
    lease = claim_quota_recheck(ledger, clock=lambda: now + 1)
    assert fail_quota_recheck(ledger, lease, worker_exited=True, clock=lambda: now + 2)
    updated = ledger.get_account(lease.account_id)
    assert "access_token" not in updated
    assert updated[M]["state"] == "pending_validation"
    assert updated[M]["pending"] == credentials
    assert updated[M]["observation"]["code"] == "upstream_timeout"
    assert claim_quota_recheck(ledger, clock=lambda: now + 61) is None
    assert claim_quota_recheck(ledger, clock=lambda: now + 62).account_id == lease.account_id


def test_obsolete_pending_proof_cannot_publish_new_credentials(scenario):
    ledger, _, now = scenario
    _pending(ledger, now)
    lease = claim_quota_recheck(ledger, clock=lambda: now + 1)
    with ledger._transaction(write=True) as db:
        db.execute("UPDATE accounts SET payload = json_set(payload, ?, ?) WHERE id = ?",
                   (f"$.{M}.pending.access_token", "fixture-new-candidate", lease.account_id))
    with pytest.raises(LedgerUnavailable, match="account changed"):
        read_quota_recheck(ledger, lease, clock=lambda: now + 2)
    with pytest.raises(LedgerUnavailable, match="account changed"):
        complete_quota_recheck(ledger, lease, _proof(now), worker_exited=True, clock=lambda: now + 2)
    candidate = ledger.get_account(lease.account_id)
    assert "access_token" not in candidate
    assert candidate[M]["pending"]["access_token"] == "fixture-new-candidate"
    assert release_quota_recheck(ledger, lease, worker_exited=True)


@pytest.mark.parametrize(("mode", "requests", "state", "observation"), [
    ("success", ["me", "plan", "quota"], "ready", None),
    ("workspace_mismatch", ["me", "plan"], "review_required", "identity_mismatch"),
    ("paid_plan", ["me", "plan", "quota"], "ready", None),
    ("auth_invalid", ["me"], "review_required", "upstream_401"),
])
def test_validates_pending_credentials_through_offline_subprocess(
        runtime, tmp_path, caplog, mode, requests, state, observation):
    gate, ledger, row = runtime
    calls = tmp_path / "validation-calls"
    command = [*_python(_FAKE_UPSTREAM), str(calls), "pending_" + mode]
    with gate.instance():
        credentials = _pending(ledger, time.time(), replace_existing=True)
        assert runner.run_quota_recheck(ledger, command, timeout=5) is (state == "ready")
    assert calls.read_text().splitlines() == requests
    updated = ledger.get_account(row[ID_FIELD])
    managed = updated[M]
    assert managed["state"] == state and "pending" not in managed
    assert (managed["active_revision"], managed["credential_revision"], managed["quota_remaining"]) == (
        (2, 2, 1) if state == "ready" else (1, 1, 3))
    assert updated["access_token"] == (credentials["access_token"] if state == "ready" else row["access_token"])
    assert managed["plan_type"] == ("plus" if mode == "paid_plan" else "free")
    assert (managed["observation"] and managed["observation"]["code"]) == observation
    assert credentials["access_token"] not in caplog.text
