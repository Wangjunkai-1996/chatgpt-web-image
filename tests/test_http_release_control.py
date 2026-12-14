"""Exercise the installed HTTP factory and local release commands without upstream calls."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time

import pytest
from fastapi.testclient import TestClient

from cgimg import http_accounts, http_api, http_release, http_worker_cleanup
from cgimg.http_managed_schema import M, timestamp
from tests.test_http_account_export import _managed_row
from tests.test_http_api import HEADERS, IMAGE, KEY, post
from tests.test_http_managed import DIGEST, PUT, command as management_command


@pytest.fixture
def release_env(monkeypatch):
    # Pytest's default temporary path can exceed the Unix socket address limit.
    with TemporaryDirectory(prefix="cgimg-", dir="/tmp") as directory:
        root = Path(directory)
        state = root / "release" / "state"
        state.parent.mkdir(mode=0o700)
        ledger = root / "accounts" / "auth.json"
        ledger.parent.mkdir(mode=0o700)
        ledger.write_text(json.dumps({"version": 2, "accounts": [{"access_token": "synthetic-token"}]}))
        api_key = root / "api-key"
        api_key.write_text(KEY)
        monkeypatch.setenv("APPDATA", str(root / "cli"))
        monkeypatch.setenv("CGIMG_API_KEY_FILE", str(api_key))
        monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(ledger.parent))
        monkeypatch.setenv(http_release.STATE_ENV, str(state))
        for name in ("CGIMG_MANAGEMENT_KEY_FILE", "CGIMG_SOURCE_INSTANCE", "CGIMG_TARGET_INSTANCE",
                     "CGIMG_MANAGEMENT_DIGEST_KEY_FILE", "CGIMG_IMAGE_EVENT_LOG_DIR",
                     http_release.ADMITTED_ENV, http_release.INSTANCE_FD_ENV):
            monkeypatch.delenv(name, raising=False)
        yield state, ledger


def command(*args, exit_code=0):
    result = subprocess.run([sys.executable, "-m", "cgimg.http_release_control", *args],
                            capture_output=True, text=True, timeout=10, check=False)
    assert result.returncode == exit_code, (result.stdout, result.stderr)
    return json.loads(result.stdout) if result.stdout else result.stderr


def test_sqlite_readonly_cannot_initialize_or_control_json(release_env, monkeypatch):
    state, ledger = release_env
    ledger_before = ledger.read_bytes()
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_BACKEND", "sqlite-readonly")
    assert "failed" in command("initialize", exit_code=1)
    assert not list(state.parent.iterdir())

    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_BACKEND", "json")
    command("initialize")
    state_before = state.read_bytes()
    with TestClient(http_api.application()):
        monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_BACKEND", "sqlite-readonly")
        assert "failed" in command("status", exit_code=1)
        assert "failed" in command("drain", exit_code=1)

    assert state.read_bytes() == state_before
    assert ledger.read_bytes() == ledger_before


def test_local_release_commands_wait_for_admitted_work_and_persist_freeze(release_env):
    state, ledger = release_env
    initialized = command("initialize")
    assert initialized["mode"] == "running"
    app = http_api.application()
    started, finish = Event(), Event()

    def generate(_payload):
        started.set()
        assert finish.wait(5)
        with http_accounts._locked():
            rows = http_accounts._read_all(migrate=False)
            rows[0]["fixture_settled"] = True
            http_accounts._save_all(rows)
        return [dict(IMAGE)]

    app.state.generate = generate
    socket_path = state.with_suffix(".sock")
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as executor:
        initial = command("status")
        assert initial["revision"] == initialized["revision"]
        assert initial["requests"] == 0
        assert stat.S_IMODE(socket_path.stat().st_mode) == 0o600
        assert "failed" in command("initialize", exit_code=1)

        accepted = executor.submit(post, client)
        try:
            assert started.wait(3)
            draining = command("drain")
            revision = draining["revision"]
            assert draining["mode"] == "draining" and draining["requests"] == 1
            assert draining["drain_started_by_this_process"] and not draining["can_freeze"]
            assert "error" in command("freeze", revision, exit_code=1)
            rejected = post(client)
            assert rejected.status_code == 503 and rejected.json()["error"]["code"] == "service_maintenance"
        finally:
            finish.set()
        assert accepted.result(timeout=3).status_code == 200
        assert json.loads(ledger.read_bytes())["accounts"][0]["fixture_settled"] is True

        drained = command("status")
        assert drained["can_freeze"] and drained["requests"] == 0
        assert "error" in command("freeze", initialized["revision"], exit_code=1)
        assert command("status")["revision"] == revision
        frozen = command("freeze", revision)
        assert frozen["mode"] == "frozen" and frozen["revision"] != revision
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz", headers=HEADERS).status_code == 503
    assert not socket_path.exists()

    app = http_api.application()
    app.state.generate = lambda _: [dict(IMAGE)]
    with TestClient(app) as restarted:
        persisted = command("status")
        assert persisted["mode"] == "frozen" and persisted["revision"] == frozen["revision"]
        assert post(restarted).status_code == 503
        assert command("resume")["mode"] == "running"
        assert post(restarted).status_code == 200


@pytest.mark.parametrize("invalid", [None, "invalid JSON", "wrong backend", "wrong ledger"])
def test_release_factory_fails_closed_with_missing_or_invalid_state(release_env, invalid):
    state, ledger = release_env
    if invalid is not None:
        command("initialize")
        record = json.loads(state.read_text())
        if invalid == "wrong backend":
            record["backend"] = "sqlite"
        if invalid == "wrong ledger":
            record["ledger"] += ".other"
        state.write_text(invalid if invalid == "invalid JSON" else json.dumps(record))
    before = ledger.read_bytes()
    app = http_api.application()
    app.state.generate = lambda _: pytest.fail("generation reached upstream without valid release state")
    with TestClient(app) as client:
        status = command("status")
        assert status["mode"] == "frozen" and status["revision"] is None
        assert not status["can_freeze"]
        assert "error" in command("resume", exit_code=1)
        assert client.get("/healthz").status_code == 200
        assert post(client).json()["error"]["code"] == "service_maintenance"
        with pytest.raises(http_accounts.StoreUnavailable):
            http_accounts._save_all([])
    assert ledger.read_bytes() == before
    assert state.exists() == (invalid is not None)


def test_restart_cannot_authorize_freezing_a_predecessors_drain(release_env):
    command("initialize")
    with TestClient(http_api.application()):
        first = command("drain")
        assert first["can_freeze"]
    with TestClient(http_api.application()):
        restarted = command("status")
        assert restarted["mode"] == "draining" and restarted["revision"] == first["revision"]
        assert not restarted["can_freeze"] and not restarted["drain_started_by_this_process"]
        assert "error" in command("freeze", first["revision"], exit_code=1)
        assert "error" in command("drain", exit_code=1)
        assert command("resume")["mode"] == "running"
        second = command("drain")
        assert second["can_freeze"] and second["revision"] != first["revision"]


def test_json_replacement_preserves_paused_history_and_existing_permit(release_env, tmp_path, monkeypatch):
    state, ledger = release_env
    with monkeypatch.context() as setup:
        row, _ = _managed_row(tmp_path, setup)
    at = timestamp(time.time() - 1)
    row[M].update(state="paused", desired_state="paused", next_check_at=None, quota_remaining=None,
                  usage_balance_uncertain=True, last_used_at=at,
                  recent_usage=[{"seq": row[M]["usage_revision"], "at": at, "outcome": "failure",
                                 "charge": "unknown", "stage": "poll", "code": "upstream_timeout"}])
    original = json.dumps({"version": 2, "accounts": [row, {"access_token": "other-account"}]}).encode()
    ledger.write_bytes(original)
    command("initialize")
    instance_path = state.with_suffix(".instance")
    inode = instance_path.stat().st_ino
    with TestClient(http_api.application()) as old:
        drained = command("drain")
        assert drained["drain_started_by_this_process"]
        assert not drained["can_freeze"] and drained["ledger"]["uncertain_balances"] == 1
        assert post(old).json()["error"]["code"] == "service_maintenance"
    snapshot = state.read_bytes()
    replacement = http_api.application()
    replacement.state.generate = lambda _: [dict(IMAGE)]
    with TestClient(replacement) as new:
        assert command("status")["revision"] == drained["revision"]
        assert new.get("/healthz").status_code == 200
        assert post(new).json()["error"]["code"] == "service_maintenance"
        assert state.read_bytes() == snapshot
        resumed = command("resume")
        assert resumed["ledger"] == drained["ledger"] and resumed["mode"] == "running"
        assert post(new).status_code == 200
    assert ledger.read_bytes() == original
    assert instance_path.stat().st_ino == inode


def test_release_factory_requires_distinct_state_directory(release_env, monkeypatch):
    _, ledger = release_env
    monkeypatch.setenv(http_release.STATE_ENV, str(ledger.with_name("state")))
    with pytest.raises(RuntimeError, match="separate state and HTTP account directories"):
        http_api.application()


def test_running_release_refuses_business_when_ledger_disappears(release_env, monkeypatch):
    state, ledger = release_env
    command("initialize")
    management_key = state.parent / "management-key"
    management_key.write_text("local-management-key-for-tests")
    digest = state.parent / "digest-key"
    digest.write_bytes(DIGEST)
    monkeypatch.setenv("CGIMG_MANAGEMENT_KEY_FILE", str(management_key))
    monkeypatch.setenv("CGIMG_MANAGEMENT_DIGEST_KEY_FILE", str(digest))
    monkeypatch.setenv("CGIMG_SOURCE_INSTANCE", "auth-test")
    monkeypatch.setenv("CGIMG_TARGET_INSTANCE", "image-test")
    monkeypatch.setenv("CGIMG_HTTP_MAINTENANCE_ENABLED", "0")
    headers = {"Authorization": "Bearer " + management_key.read_text()}
    app = http_api.application()
    app.state.generate = lambda _: pytest.fail("generation reached dispatch without a ledger")
    with TestClient(app) as client:
        assert client.put(PUT, headers=headers, json=management_command()).status_code == 202
        ledger.unlink()
        assert command("status")["ledger"] is None
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz", headers=HEADERS).status_code == 503
        assert post(client).status_code == 503
        rejected = client.put(PUT, headers=headers, json=management_command(2, reason="reauthorize"))
        assert rejected.status_code == 503
        assert not ledger.exists()
        with pytest.raises(http_accounts.StoreUnavailable):
            http_accounts._save_all([])
        assert not ledger.exists()


def test_failed_resume_directory_sync_blocks_admission_after_restart(release_env, monkeypatch):
    state, ledger = release_env
    command("initialize")
    marker = state.with_suffix(".pending")
    before = ledger.read_bytes()
    synced_directory_before_replace = Event()
    failed_directory_after_replace = Event()

    with TestClient(http_api.application()) as client:
        freeze_revision = command("drain")["revision"]
        command("freeze", freeze_revision)
        fsync = http_release.os.fsync

        def fail_after_replace(fd):
            if stat.S_ISDIR(http_release.os.fstat(fd).st_mode) and marker.is_file():
                if json.loads(state.read_text())["mode"] == "running":
                    assert synced_directory_before_replace.is_set()
                    failed_directory_after_replace.set()
                    raise OSError("synthetic directory sync failure")
                synced_directory_before_replace.set()
            return fsync(fd)

        with monkeypatch.context() as patch:
            patch.setattr(http_release.os, "fsync", fail_after_replace)
            assert "error" in command("resume", exit_code=1)

        assert failed_directory_after_replace.is_set()
        assert json.loads(state.read_text())["mode"] == "running"
        assert marker.is_file()
        status = command("status")
        assert status["mode"] == "frozen" and status["revision"] is None
        assert client.get("/readyz", headers=HEADERS).status_code == 503
        assert post(client).json()["error"]["code"] == "service_maintenance"

    app = http_api.application()
    app.state.generate = lambda _: pytest.fail("generation reached dispatch with unresolved permit")
    with TestClient(app) as restarted:
        status = command("status")
        assert status["mode"] == "frozen" and status["revision"] is None
        assert "error" in command("resume", exit_code=1)
        assert post(restarted).status_code == 503
        with pytest.raises(http_accounts.StoreUnavailable):
            http_accounts._save_all([])
    assert marker.is_file()
    assert ledger.read_bytes() == before


def test_freeze_refuses_missing_ledger_or_persistent_lease(release_env):
    _, ledger = release_env
    command("initialize")
    original = ledger.read_bytes()
    record = json.loads(original)
    record["accounts"][0]["_cgimg_http_lease"] = {"id": "expired-fixture", "expires": 1}
    ledger.write_text(json.dumps(record))
    with TestClient(http_api.application()):
        draining = command("drain")
        assert draining["ledger"]["expired_leases"] == 1
        assert draining["ledger"]["oldest_expired_lease_seconds"] > 0
        assert not draining["can_freeze"]
        ledger.unlink()
        assert command("status")["ledger"] is None
        assert "error" in command("freeze", draining["revision"], exit_code=1)


def test_freeze_refuses_after_settlement_failure(release_env, monkeypatch):
    command("initialize")
    monkeypatch.setattr(http_worker_cleanup, "_settlement_failures", 0)
    with TestClient(http_api.application()):
        draining = command("drain")
        assert draining["can_freeze"]
        http_worker_cleanup.record_settlement_failure()
        status = command("status")
        assert status["settlement_failures"] == 1 and not status["can_freeze"]
        assert "error" in command("freeze", draining["revision"], exit_code=1)
