"""Exercise isolated SQLite commands through the private HTTP contract."""
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Barrier
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cgimg import http_accounts, http_sqlite_admin, http_sqlite_readonly
from cgimg.http_account_proof import Proof
from cgimg.http_managed_schema import CREDENTIAL_FIELDS, M, _binding_aliases, timestamp
from cgimg.http_management_api import Settings, mount
from cgimg.http_sqlite_generation import (
    claim_generation, finish_generation, generation_status, pending_generations, record_generation_debit,
    record_submit_intent,
)
from cgimg.http_sqlite_maintenance import claim_quota_recheck, release_quota_recheck
from cgimg.http_sqlite_ledger import LedgerUnavailable, SqliteLedger
from cgimg.http_sqlite_recovery import recover_sqlite_instance
from cgimg.http_sqlite_refresh import complete_refresh, reserve_refresh
from tests.test_http_managed import DIGEST, FAKE_ACCESS, FAKE_REFRESH, GET, PUT, command, ready, without_as_of
from tests.test_http_sqlite_permit import _replace, stores


@pytest.fixture
def api(stores, tmp_path, monkeypatch):
    permit, _, ledger, _, target = stores
    _replace(permit, target, "running")
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path / "synthetic-json"))
    monkeypatch.delenv("CGIMG_HTTP_RELEASE_STATE", raising=False)
    digest = tmp_path / "digest-key"
    digest.write_bytes(DIGEST)
    app = FastAPI()
    app.state.cancelled = []
    mount(app, Settings("m" * 32, "auth-test", "image-test", digest), "p" * 32,
          lambda identifier, lease: app.state.cancelled.append((identifier, lease)),
          query=partial(http_sqlite_readonly.query, ledger),
          receive=partial(http_sqlite_admin.receive, ledger))
    client = TestClient(app, headers={"Authorization": "Bearer " + "m" * 32})
    return client, ledger


def _assert_error(response, status, code):
    assert (response.status_code, response.json()) == (status, {"code": code})
    assert response.headers["cache-control"] == "no-store"


def test_sqlite_command_revision_and_replay(api):
    client, ledger = api
    body = command()
    response = client.put(PUT, json=body, headers={"Authorization": "Bearer " + "p" * 32})
    _assert_error(response, 401, "invalid_management_key")
    accepted = client.put(PUT, json=body)
    assert accepted.status_code == 202
    assert accepted.json()["row"]["state"] == "pending_validation"
    assert accepted.json()["row"]["active_revision"] == 0
    assert FAKE_ACCESS not in accepted.text and FAKE_REFRESH not in accepted.text
    with ledger._transaction(write=True) as db:
        account_id, = db.execute("SELECT id FROM accounts").fetchone()
        db.execute("""
            CREATE TRIGGER fail_replay BEFORE UPDATE ON accounts
            BEGIN SELECT RAISE(ABORT, 'replay must not update the account'); END
        """)
    assert ledger.get_account(account_id)[M]["pending"] == body["credentials"]
    replay = client.put(PUT, json=body)
    assert replay.status_code == 200
    assert without_as_of(replay.json()) == without_as_of(accepted.json()) == without_as_of(client.get(GET).json())
    _assert_error(client.put(PUT, json={**body, "reason": "resume"}), 409, "operation_conflict")
    _assert_error(client.put(PUT, json={**body, "managed_revision": 2}), 409, "operation_conflict")
    with ledger._transaction(write=True) as db:
        db.execute("DROP TRIGGER fail_replay")
    paused = client.put(PUT, json=command(2, "paused", "operator_pause"))
    assert paused.status_code == 202
    assert (paused.json()["row"]["state"], paused.json()["row"]["active_revision"]) == ("paused", 2)
    assert "pending" not in ledger.get_account(account_id)[M]
    _assert_error(client.put(PUT, json=body), 409, "stale_revision")
    assert not http_accounts._path().exists()


def test_delete_wipes_credentials_but_retains_identity_aliases(api):
    client, ledger = api
    _, account_id = ready()
    source_row, = http_accounts._read_all(migrate=False)
    ledger.insert_account(source_row)
    _assert_error(client.put(PUT.replace("/7", "/8"), json=command()), 409, "binding_conflict")
    deletion = command(2, "removed", "source_deleted", permanent=True)
    removed = client.put(PUT, json=deletion)
    assert removed.status_code == 202
    assert removed.json()["row"]["terminal_blocked"] is True
    assert removed.json()["row"]["state"] == "removed"
    assert without_as_of(client.put(PUT, json=deletion).json()) == without_as_of(removed.json())
    row = ledger.get_account(account_id)
    assert not set(CREDENTIAL_FIELDS) & row.keys()
    expected = {"id:" + account_id, "identity:web-user", "email:sample@example.test"}
    assert _binding_aliases(row) == expected
    with ledger._transaction() as db:
        assert {alias for alias, in db.execute("SELECT alias FROM aliases")} == expected
    _assert_error(client.put(PUT, json=command(3, reason="resume")), 409, "terminal_binding")
    _assert_error(client.put(PUT.replace("/7", "/8"), json=command()), 409, "binding_conflict")


@pytest.mark.parametrize("holder_kind", ["same_account", "shared_alias", "maintenance"])
def test_replay_reports_hold_but_new_command_waits_for_release(api, holder_kind):
    client, ledger = api
    body, account_id = ready()
    source_row, = http_accounts._read_all(migrate=False)
    if holder_kind == "maintenance":
        source_row[M]["next_check_at"] = timestamp(time.time() - 1)
    ledger.insert_account(source_row)
    if holder_kind == "maintenance":
        work = claim_quota_recheck(ledger)
        assert work
        hold_reason = "maintenance_lease"
    else:
        holder = account_id
        if holder_kind == "shared_alias":
            holder = "legacy"
            ledger.insert_account({http_accounts.ID_FIELD: holder, "user_id": "web-user"})
        lease_id = ledger.reserve_identity(holder)
        assert lease_id
        hold_reason = "generation_lease"
    replay = client.put(PUT, json=body)
    assert replay.status_code == 200
    assert replay.json()["row"]["dispatch_block_reason"] == hold_reason
    assert without_as_of(replay.json()) == without_as_of(client.get(GET).json())
    paused = command(2, "paused", "operator_pause")
    _assert_error(client.put(PUT, json=paused), 503, "account_store_unavailable")
    assert ledger.get_account(account_id) == source_row
    if holder_kind == "maintenance":
        assert release_quota_recheck(ledger, work, worker_exited=True)
    else:
        assert ledger.release_reservation(holder, lease_id)
    assert client.put(PUT, json=paused).status_code == 202
    assert client.app.state.cancelled == []


@pytest.mark.parametrize("stage", ["before_submit", "debited", "unknown"])
def test_revoke_fences_own_attempt_until_safe_to_apply_revision(api, stage):
    client, ledger = api
    old_command, account_id = ready()
    original_row, = http_accounts._read_all(migrate=False)
    ledger.insert_account(original_row)
    attempt = claim_generation(ledger, account_id, time.time() + 10)
    assert attempt
    if stage != "before_submit":
        assert record_submit_intent(ledger, attempt)
    assert not generation_status(ledger, attempt).submission_blocked

    revoke = command(2, "paused", "operator_pause") if stage == "before_submit" else command(
        2, "removed", "source_deleted", permanent=True)
    before = without_as_of(client.get(GET).json())
    before_revision = before["row"].pop("row_revision")
    for index in range(2):
        _assert_error(client.put(PUT, json=revoke), 503, "account_store_unavailable")
        assert generation_status(ledger, attempt).submission_blocked
        assert pending_generations(ledger) == [attempt]
        assert ledger.get_account(account_id) == original_row
        current = without_as_of(client.get(GET).json())
        revision = current["row"].pop("row_revision")
        if index == 0:
            assert revision > before_revision
            before_revision = revision
        else:
            assert revision == before_revision
        assert current == before
    assert client.put(PUT, json=old_command).status_code == 200
    assert not record_submit_intent(ledger, attempt)
    expected_cancel = [(account_id, attempt.lease_id)] if stage == "before_submit" else []
    assert client.app.state.cancelled == expected_cancel

    if stage == "unknown":
        assert not finish_generation(ledger, attempt, "not_sent", worker_exited=True)
        assert not finish_generation(ledger, attempt, "used", worker_exited=True, failure_code="lease_revoked")
        assert ledger.get_account(account_id) == original_row
        assert pending_generations(ledger) == [attempt]
        return

    if stage == "debited":
        assert record_generation_debit(ledger, attempt)
        assert not finish_generation(ledger, attempt, "used", delivered=True, worker_exited=True)
        assert finish_generation(ledger, attempt, "used", worker_exited=True, failure_code="lease_revoked")
    else:
        assert not finish_generation(ledger, attempt, "not_sent", worker_exited=False)
        assert finish_generation(ledger, attempt, "not_sent", worker_exited=True)
    assert pending_generations(ledger) == []
    applied = client.get(GET)
    replay = client.put(PUT, json=revoke)
    assert replay.status_code == 200 and without_as_of(replay.json()) == without_as_of(applied.json())
    row = ledger.get_account(account_id)
    assert row[M]["state"] == revoke["desired_state"] and row[M]["active_revision"] == 2
    assert claim_generation(ledger, account_id, time.time() + 10) is None
    if stage == "debited":
        assert not set(CREDENTIAL_FIELDS) & row.keys()
        event, = row[M]["recent_usage"]
        assert (event["outcome"], event["charge"], event["code"]) == ("failure", "used", "lease_revoked")


def test_restart_applies_waiting_revoke_when_concurrent_claims_arrive(api, stores):
    client, ledger = api
    permit, _, _, gate, _ = stores
    _, account_id = ready()
    row, = http_accounts._read_all(migrate=False)
    ledger.insert_account(row)
    attempt = claim_generation(ledger, account_id, time.time() + 10)
    assert attempt
    pause = command(2, "paused", "operator_pause")
    remove = command(3, "removed", "operator_remove")
    _assert_error(client.put(PUT, json=pause), 503, "account_store_unavailable")
    _assert_error(client.put(PUT, json=remove), 503, "account_store_unavailable")
    with gate.instance():
        pass
    restarted = SqliteLedger.open_guarded(ledger.path.parent, ledger.identity, permit)
    start = Barrier(3, timeout=1)

    def claim():
        start.wait()
        return claim_generation(restarted, account_id, time.time() + 10)

    with ThreadPoolExecutor(max_workers=2) as pool:
        candidates = [pool.submit(claim) for _ in range(2)]
        start.wait()
        with recover_sqlite_instance(restarted) as recovered:
            assert recovered.not_sent == 1
        assert all(candidate.result() is None for candidate in candidates)
    assert pending_generations(restarted) == []
    assert restarted.get_account(account_id)[M]["state"] == "paused"
    assert client.put(PUT, json=pause).status_code == 200
    assert client.put(PUT, json=remove).status_code == 202
    assert client.put(PUT, json=remove).status_code == 200


def test_waiting_revoke_preserves_verified_inflight_refresh(api):
    client, ledger = api
    _, account_id = ready()
    original, = http_accounts._read_all(migrate=False)
    ledger.insert_account(original)
    now = time.time()
    attempt = claim_generation(ledger, account_id, now + 30)
    assert attempt
    assert reserve_refresh(ledger, attempt, expected_access_token=original["access_token"])
    pause = command(2, "paused", "operator_pause")
    _assert_error(client.put(PUT, json=pause), 503, "account_store_unavailable")
    assert client.app.state.cancelled == []
    assert reserve_refresh(ledger, attempt, expected_access_token=original["access_token"]) is None
    assert not finish_generation(ledger, attempt, "not_sent", worker_exited=True)
    updated = {"access_token": "synthetic-new-access", "refresh_token": "synthetic-new-refresh"}
    proof = Proof("web-user", "sample@example.test", "personal", None, None)
    assert not complete_refresh(ledger, attempt, updated, proof, clock=lambda: now + 30)
    assert complete_refresh(ledger, attempt, updated, proof)
    assert not record_submit_intent(ledger, attempt, expected_access_token=updated["access_token"])
    assert finish_generation(ledger, attempt, "not_sent", worker_exited=True)
    paused = ledger.get_account(account_id)
    assert paused[M]["state"] == "paused"
    assert paused[M]["credential_revision"] == original[M]["credential_revision"] + 1
    assert all(paused[key] == value for key, value in updated.items())
    assert client.put(PUT, json=pause).status_code == 200


def test_waiting_revoke_write_failure_keeps_attempt_and_account(api):
    client, ledger = api
    _, account_id = ready()
    row, = http_accounts._read_all(migrate=False)
    ledger.insert_account(row)
    attempt = claim_generation(ledger, account_id, time.time() + 10)
    pause = command(2, "paused", "operator_pause")
    _assert_error(client.put(PUT, json=pause), 503, "account_store_unavailable")
    with ledger._transaction(write=True) as db:
        db.execute("""
            CREATE TRIGGER reject_pause BEFORE UPDATE ON accounts
            BEGIN SELECT RAISE(ABORT, 'fixture account update failure'); END
        """)
    with pytest.raises(LedgerUnavailable):
        finish_generation(ledger, attempt, "not_sent", worker_exited=True)
    assert generation_status(ledger, attempt).outcome is None
    assert pending_generations(ledger) == [attempt]
    assert ledger.get_account(account_id) == row
    with ledger._transaction(write=True) as db:
        db.execute("DROP TRIGGER reject_pause")
    assert finish_generation(ledger, attempt, "not_sent", worker_exited=True)
    assert client.put(PUT, json=pause).status_code == 200


def test_frozen_permit_and_alias_write_failure_leave_account_unchanged(api, stores):
    client, ledger = api
    permit, _, _, _, target = stores
    body, account_id = ready()
    source_row, = http_accounts._read_all(migrate=False)
    ledger.insert_account(source_row)
    original = client.get(GET).json()
    deletion = command(2, "removed", "source_deleted", permanent=True)
    _replace(permit, target, "frozen")
    for pending in (body, deletion):
        _assert_error(client.put(PUT, json=pending), 503, "account_store_unavailable")
    assert without_as_of(client.get(GET).json()) == without_as_of(original)
    _replace(permit, target, "running")
    with ledger._transaction(write=True) as db:
        db.execute("""
            CREATE TRIGGER fail_alias_change BEFORE DELETE ON aliases
            BEGIN SELECT RAISE(ABORT, 'fixture alias failure'); END
        """)
    _assert_error(client.put(PUT, json=deletion), 503, "account_store_unavailable")
    assert ledger.get_account(account_id) == source_row
    assert without_as_of(client.get(GET).json()) == without_as_of(original)
    with ledger._transaction() as db:
        assert {alias for alias, in db.execute("SELECT alias FROM aliases")} == _binding_aliases(source_row)
