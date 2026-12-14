"""Check SQLite HTTP writer startup and readiness."""
import json

import pytest
from fastapi.testclient import TestClient

from cgimg import http_accounts, http_api
from cgimg.http_accounts import ID_FIELD
from cgimg.http_managed_schema import CREDENTIAL_FIELDS, M, timestamp
from cgimg.http_release import ReleaseGate, WriteDenied
from cgimg.http_sqlite_ledger import LedgerUnavailable, SqliteLedger
from tests.test_http_account_export import _managed_row
from tests.test_http_api import HEADERS, KEY
from tests.test_http_sqlite_readonly_api import acceptance  # noqa: F401


@pytest.fixture
def writer(acceptance, tmp_path, monkeypatch):
    ledger, _ = acceptance
    permit = tmp_path / "release" / "state"
    permit.parent.mkdir(mode=0o700)
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_BACKEND", "sqlite")
    monkeypatch.setenv("CGIMG_HTTP_RELEASE_STATE", str(permit))
    return ReleaseGate(permit, ledger.path, sqlite_identity=ledger.identity)


@pytest.mark.parametrize("permit_value", ["", "relative/path"])
def test_writer_requires_an_absolute_permit_path(writer, monkeypatch, permit_value):
    monkeypatch.setenv("CGIMG_HTTP_RELEASE_STATE", permit_value)
    with pytest.raises(RuntimeError, match="absolute CGIMG_HTTP_RELEASE_STATE"):
        http_api.application()


@pytest.mark.parametrize("mode, target_change", [
    ("missing", {}), ("json", {}), ("pending", {}), ("frozen", {}), ("draining", {}),
    ("running", {"path": "/wrong-ledger.sqlite3"}), ("running", {"ledger_id": "another-ledger"}),
    ("running", {"batch_id": "another-batch"}), ("running", {"schema_version": 99991}),
])
def test_writer_refuses_startup_without_matching_running_permit(writer, mode, target_change):
    writer.lock_path.touch(mode=0o600)
    writer.instance_path.touch(mode=0o600)
    record = {"version": 2, "target": {**writer._target, **target_change},
              "mode": "running" if mode == "pending" else mode, "revision": "fixture"}
    if mode == "json":
        record = {"backend": "json", "ledger": str(http_accounts._path()), "mode": "running", "revision": "fixture"}
    if mode == "pending":
        writer.pending_path.touch(mode=0o600)
    if mode != "missing":
        writer.path.write_text(json.dumps(record))
    with pytest.raises(WriteDenied, match="frozen"), TestClient(http_api.application()):
        pytest.fail("Writer entered the running lifespan without its permit")
    assert not writer.path.with_suffix(".sock").exists()
    assert not http_accounts._path().exists()


def test_writer_refuses_to_create_a_missing_ledger(writer, tmp_path, monkeypatch):
    missing = tmp_path / "wrong-directory"
    monkeypatch.setenv("CGIMG_HTTP_SQLITE_DIR", str(missing))
    with pytest.raises(LedgerUnavailable):
        http_api.application()
    assert not missing.exists()


def test_writer_readiness_counts_configured_and_distinct_accounts(writer, acceptance, tmp_path, monkeypatch):
    isolated, _ = acceptance
    with monkeypatch.context() as setup:
        setup.setenv("CGIMG_HTTP_ACCOUNT_BACKEND", "json")
        managed, now = _managed_row(tmp_path, setup)
    managed[M].update(state="removed", desired_state="removed")
    removed = {name: value for name, value in managed.items() if name not in CREDENTIAL_FIELDS}
    writer.lock_path.touch(mode=0o600)
    writer.instance_path.touch(mode=0o600)
    writer.path.write_text(json.dumps({"version": 2, "target": writer._target,
                                       "mode": "running", "revision": "fixture"}))
    ledger = SqliteLedger.open_guarded(isolated.path.parent, isolated.identity, writer.path)

    with TestClient(http_api.create_app(KEY, sqlite_writer=ledger)) as client:
        for row in ({ID_FIELD: "tokenless", "access_token": " \t "}, removed):
            ledger.insert_account(row)
            ready = client.get("/readyz", headers=HEADERS)
            assert ready.status_code == 503 and ready.json()["error"]["code"] == "upstream_not_configured"
        ledger.insert_account({ID_FIELD: "cooling", "access_token": "synthetic-cooldown",
                               "restore_at": timestamp(now + 3600)})
        ready = client.get("/readyz", headers=HEADERS)
        assert ready.status_code == 200 and ready.json()["accounts"] == 0
        for account_id in ("first", "second"):
            ledger.insert_account({ID_FIELD: account_id, "user_id": "shared", "access_token": account_id})
        ready = client.get("/readyz", headers=HEADERS)
        assert ready.status_code == 200 and ready.json()["accounts"] == 1
        assert ledger.reserve_identity("first")
        ready = client.get("/readyz", headers=HEADERS)
        assert ready.status_code == 200 and ready.json()["accounts"] == 0
