"""Exercise the explicit SQLite runtime's drain, freeze and recovery offline."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import subprocess
import sys
from threading import Event
import time

import pytest
from fastapi.testclient import TestClient

from cgimg import http_api, http_management_api
from cgimg.http_accounts import ID_FIELD
from cgimg.http_release import WriteDenied, maintenance_claim
from cgimg.http_sqlite_generation import claim_generation, pending_generations, record_submit_intent
from cgimg.http_sqlite_ledger import LedgerUnavailable, SqliteLedger, _reserve_aliases, initialize_isolated
from cgimg.http_sqlite_rollback_permit import authorize_same_ledger
from cgimg.http_sqlite_snapshot_verify import frozen_state_sha256
from tests.test_http_api import HEADERS, IMAGE, KEY, post
from tests.test_http_release_control import command, release_env
from tests.test_http_sqlite_permit import _replace


@pytest.fixture
def sqlite_release(release_env):
    state, _ = release_env
    command("initialize")  # Creates the original permit lock and instance inodes.
    original = initialize_isolated(state.parent.parent / "sqlite", "synthetic-drain")
    writer = SqliteLedger.open_guarded(original.path.parent, original.identity, state)
    _replace(state, writer._write_gate._target, "running")
    writer.insert_account({ID_FIELD: "fixture", "access_token": "synthetic-token"})
    flags = ("--sqlite-dir", str(writer.path.parent), "--ledger-id", original.identity.ledger_id,
             "--batch", original.identity.batch_id, "--schema-version", str(original.identity.version))
    return writer, state, flags


def test_http_admission_does_not_wait_for_permit_lock(sqlite_release):
    writer, _, _ = sqlite_release
    gate = writer._write_gate
    settings = http_management_api.Settings("m" * 32, "source", "target", None)
    app = http_api.create_app(KEY, sqlite_writer=writer, management=settings, maintenance_enabled=False)
    app.state.generate = lambda _: [dict(IMAGE)]
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=3) as pool:
        with gate._locked(fcntl.LOCK_EX):
            image = pool.submit(post, client)
            management = pool.submit(client.put, "/internal/accounts/source/1",
                                     headers={"Authorization": "Bearer " + settings.key})
            health = pool.submit(client.get, "/healthz")
            image_response = image.result(timeout=2)
            management_response = management.result(timeout=2)
            assert image_response.status_code == management_response.status_code == 503
            assert image_response.json()["error"]["code"] == "service_maintenance"
            assert management_response.json() == {"code": "service_maintenance"}
            assert health.result(timeout=2).status_code == 200
        assert gate.snapshot()["requests"] == 0
        assert post(client).status_code == 200


def test_drain_waits_for_admitted_requests_and_maintenance(sqlite_release):
    writer, state, flags = sqlite_release
    gate = writer._write_gate
    both_started, work_finished = Event(), Event()
    request_started = Event()

    def maintain():
        with gate.enter("maintenance") as accepted:
            assert accepted
            both_started.set()
            assert work_finished.wait(5)
            writer.insert_account({ID_FIELD: "maintenance-completed"})

    def generate(_payload):
        request_started.set()
        assert work_finished.wait(5)
        writer.insert_account({ID_FIELD: "request-completed"})
        return [dict(IMAGE)]

    app = http_api.create_app(KEY, sqlite_writer=writer, local_release_control=True)
    app.state.generate = generate
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as pool:
        request_work = pool.submit(post, client)
        maintenance_work = pool.submit(maintain)
        try:
            assert both_started.wait(3) and request_started.wait(3)
            initial = command("status", *flags)
            assert initial["mode"] == "running" and initial["maintenance"] == initial["requests"] == 1
            assert "error" in command("status", exit_code=1)
            draining = command("drain", *flags)
            revision = draining["revision"]
            assert draining["mode"] == "draining" and not draining["drain_complete"]
            assert command("drain", *flags)["revision"] == revision
            assert post(client).json()["error"]["code"] == "service_maintenance"
            assert client.get("/readyz", headers=HEADERS).status_code == 503
            with gate.enter("maintenance") as accepted:
                assert not accepted
            with maintenance_claim(), pytest.raises(LedgerUnavailable):
                writer.insert_account({ID_FIELD: "not-admitted"})
            assert "error" in command("freeze", revision, *flags, exit_code=1)
            assert "error" in command("resume", *flags, exit_code=1)
        finally:
            work_finished.set()
        assert request_work.result(timeout=3).status_code == 200
        maintenance_work.result(timeout=3)
        status = command("status", *flags)
        assert status["drain_complete"] and not status["can_freeze"]
        assert status["maintenance"] == status["requests"] == 0
    assert not state.with_suffix(".sock").exists()
    assert writer.get_account("request-completed")
    assert writer.get_account("maintenance-completed")


def test_offline_freeze_preserves_pending_attempt_and_historical_hold(sqlite_release):
    writer, permit, flags = sqlite_release
    writer.insert_account({ID_FIELD: "historical", "user_id": "original-identity"})
    writer.insert_account({ID_FIELD: "same-identity", "user_id": "original-identity", "access_token": "fixture"})
    with writer._transaction(write=True) as db:
        _reserve_aliases(db, "historical", "old-hold", historical_seq=3)

    def freeze(revision, exit_code):
        result = subprocess.run(
            [sys.executable, "-m", "cgimg.http_sqlite_rollback_permit", str(writer.path.parent), *flags[2:],
             "--permit-path", str(permit), "--expected-draining-revision", revision],
            capture_output=True, text=True, timeout=5, check=False,
        )
        assert result.returncode == exit_code, (result.stdout, result.stderr)
        return json.loads(result.stdout)

    app = http_api.create_app(KEY, sqlite_writer=writer, local_release_control=True)
    with TestClient(app):
        attempt = claim_generation(writer, "fixture", time.time() + 30)
        assert record_submit_intent(writer, attempt)
        report = command("drain", *flags)
        revision = report["revision"]
        assert report["drain_complete"] and not report["can_freeze"]
        assert report["ledger"]["historical_holds"] == report["ledger"]["generation_reservations"] == 1
        assert freeze(revision, 1) == {"blockers": ["release_instance_busy"]}
    with pytest.raises(WriteDenied), TestClient(http_api.create_app(
            KEY, sqlite_writer=writer, local_release_control=True)):
        pass
    assert freeze("stale", 1) == {"blockers": ["draining_permit_mismatch"]}
    frozen = freeze(revision, 0)
    assert frozen["mode"] == "frozen" and frozen["revision"] != revision
    assert pending_generations(writer) == [attempt]
    authorized = authorize_same_ledger(writer.path.parent, writer.identity, permit,
                                      expected_frozen_revision=frozen["revision"],
                                      expected_state_sha256=frozen_state_sha256(writer))
    assert authorized["mode"] == "running"
    assert pending_generations(writer) == [attempt]
    assert not writer.release_reservation("historical", "old-hold")
    assert claim_generation(writer, "same-identity", time.time() + 30) is None
