"""Check that the normal HTTP factory fails closed before SQLite write startup."""
import json

import pytest
from fastapi.testclient import TestClient

from cgimg import http_accounts, http_api
from cgimg.http_release import ReleaseGate, WriteDenied
from cgimg.http_sqlite_ledger import LedgerUnavailable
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
