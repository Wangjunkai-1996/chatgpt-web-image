"""Exercise SQLite acceptance through the real HTTP factory and a temporary ledger."""
from contextlib import closing
import os
import re
import sqlite3
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from cgimg import http_accounts, http_api, http_managed
from cgimg.http_sqlite_ledger import LedgerUnavailable, initialize_isolated
from tests.test_http_api import HEADERS, KEY
from tests.test_http_image_v2 import post
from tests.test_http_managed import DIGEST, GET, PUT, command, ready, without_as_of


@pytest.fixture
def acceptance(tmp_path, monkeypatch):
    ledger = initialize_isolated(tmp_path / "sqlite", "test-batch")
    env = {"CGIMG_HTTP_ACCOUNT_BACKEND": "sqlite-readonly",
           "CGIMG_HTTP_SQLITE_DIR": str(ledger.path.parent),
           "CGIMG_HTTP_SQLITE_LEDGER_ID": ledger.identity.ledger_id,
           "CGIMG_HTTP_SQLITE_BATCH_ID": ledger.identity.batch_id,
           "CGIMG_HTTP_ACCOUNT_DIR": str(tmp_path / "staging-json"),
           "CGIMG_SOURCE_INSTANCE": "auth-test", "CGIMG_TARGET_INSTANCE": "image-test",
           "CGIMG_HTTP_MAINTENANCE_ENABLED": "1"}
    for name, value in {"CGIMG_API_KEY_FILE": KEY.encode(),
                        "CGIMG_MANAGEMENT_KEY_FILE": b"m" * 32,
                        "CGIMG_MANAGEMENT_DIGEST_KEY_FILE": DIGEST}.items():
        path = tmp_path / name
        path.write_bytes(value)
        env[name] = str(path)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("CGIMG_IMAGE_EVENT_LOG_DIR", raising=False)
    monkeypatch.delenv("CGIMG_HTTP_RELEASE_STATE", raising=False)
    return ledger, {"Authorization": "Bearer " + "m" * 32}


def test_factory_reads_sqlite_and_rejects_all_business_writes(acceptance, monkeypatch):
    ledger, management_headers = acceptance
    with monkeypatch.context() as source:
        source.setenv("CGIMG_HTTP_ACCOUNT_BACKEND", "json")
        _, identifier = ready()
        http_managed.receive("auth-test", 8, command(state="paused", reason="operator_pause"), DIGEST)
        expected = http_managed.query("auth-test", 7)["row"]
        rows = http_accounts._read_all(migrate=False)
    for row in rows:
        ledger.insert_account(row)
    ledger.insert_account({http_accounts.ID_FIELD: "legacy", "user_id": "web-user",
                           "access_token": "synthetic-legacy"})

    def unexpected(*_args, **_kwargs):
        pytest.fail("Read-only acceptance reached a business writer or JSON reader")

    monkeypatch.setattr(http_api, "Maintenance", unexpected)
    monkeypatch.setattr(http_api, "read_edit_request", unexpected)
    monkeypatch.setattr(http_accounts, "_read_all", unexpected)
    monkeypatch.setattr(http_managed, "receive", unexpected)
    app = http_api.application()
    app.state.generate = unexpected
    original_json = http_accounts._path().read_bytes()
    original_sqlite = ledger.path.read_bytes()
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 401
        ready_response = client.get("/readyz", headers=HEADERS)
        assert ready_response.status_code == 503
        assert ready_response.json()["error"]["code"] == "service_maintenance"
        assert client.get("/v2/models", headers=HEADERS).status_code == 200
        for route in ("generate", "edit"):
            assert post(client, route, headers={}).status_code == 401
            response = post(client, route, stream=True)
            assert response.status_code == 503
            assert response.json()["error"]["code"] == "service_maintenance"

        denied = client.put(PUT, headers=management_headers, content="not JSON")
        assert denied.status_code == 503 and denied.json() == {"code": "service_maintenance"}
        assert client.get(GET, headers=HEADERS).status_code == 401
        point = client.get(GET, headers=management_headers)
        assert point.headers["cache-control"] == "no-store"
        point_body = without_as_of(point.json())
        inventory_revision = point_body.pop("inventory_revision")
        assert re.fullmatch(r"[0-9a-f]{32}:[1-9][0-9]*", inventory_revision)
        # Import begins a different revision domain.
        expected["row_revision"] = point_body["row"]["row_revision"]
        assert point_body == {"target_instance": "image-test", "row": expected}
        missing = client.get(GET.replace("account_id=7", "account_id=9"), headers=management_headers)
        assert without_as_of(missing.json()) == {
            "target_instance": "image-test", "row": None, "inventory_revision": inventory_revision,
        }
        page = "/internal/accounts?source_instance=auth-test&limit=1&after_account_id="
        result = without_as_of(client.get(page + "0", headers=management_headers).json())
        assert result.pop("inventory_revision") == inventory_revision
        revision = result.pop("snapshot_revision")
        assert re.fullmatch("[0-9a-f]{64}", revision)
        assert result == {"target_instance": "image-test", "rows": [expected], "next_after_account_id": 7}
        following = client.get(page + "7", headers=management_headers).json()
        assert following.pop("snapshot_revision") == revision
        assert following["inventory_revision"] == inventory_revision
        assert following["rows"][0]["state"] == "paused" and following["next_after_account_id"] is None
        assert ledger.path.read_bytes() == original_sqlite

        reservation = ledger.reserve_identity("legacy")
        blocked = client.get(GET, headers=management_headers).json()["row"]
        assert blocked["dispatch_block_reason"] == "generation_lease"
        assert "quota_recheck_not_before" not in blocked
        assert ledger.release_reservation("legacy", reservation)

    assert http_accounts._path().read_bytes() == original_json
    assert ledger.get_account(identifier) == rows[0]


def test_readonly_ledger_rechecks_identity_after_startup(acceptance):
    ledger, management_headers = acceptance
    with TestClient(http_api.application()) as client:
        with closing(sqlite3.connect(ledger.path)) as db, db:
            db.execute("UPDATE ledger SET ledger_id = 'different-ledger'")
        response = client.get("/readyz", headers=HEADERS)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "account_store_unavailable"
        response = client.get(GET, headers=management_headers)
        assert response.status_code == 503
        assert response.json() == {"code": "account_store_unavailable"}
    with pytest.raises(LedgerUnavailable, match="identity or schema"):
        http_api.application()


def test_readonly_backend_blocks_direct_json_writes_and_worker_start(acceptance):
    ledger, _ = acceptance
    source = http_accounts._path()
    source.parent.mkdir()
    source.write_text('{"version":2,"accounts":[{"_cgimg_http_id":"legacy","access_token":"synthetic"}]}')
    original = source.read_bytes()
    for args in (["legacy"], ["managed", "lease"], ["managed", "lease", "--maintenance"]):
        script = (
            "from cgimg import http_worker; "
            "from sys import argv; "
            "http_worker.bind_account = lambda *_: exit(42); "
            "from cgimg import http_managed; "
            "http_managed.open_work = lambda *_: exit(42); "
            "http_worker.main()"
        )
        worker = subprocess.run([sys.executable, "-c", script, *args], env=os.environ.copy(),
                                capture_output=True, text=True, timeout=5, check=False)
        assert worker.returncode == 1
        assert "HTTP worker cannot run against a read-only backend" in worker.stderr
    with pytest.raises(http_accounts.StoreUnavailable, match="JSON account store is disabled"):
        http_accounts._save_all([])
    with pytest.raises(http_accounts.StoreUnavailable, match="JSON account store is disabled"):
        http_managed.query("auth-test", 7)
    with pytest.raises(http_accounts.StoreUnavailable, match="JSON account store is disabled"):
        http_managed.receive("auth-test", 7, command(), DIGEST)
    assert source.read_bytes() == original
    assert not source.with_suffix(".lock").exists()
    assert ledger.get_account("legacy") is None


@pytest.mark.parametrize(("setting", "value"), [
    ("CGIMG_HTTP_ACCOUNT_BACKEND", "sqlite-worker"),
    ("CGIMG_HTTP_ACCOUNT_BACKEND", ""),
    ("CGIMG_HTTP_SQLITE_DIR", "relative"),
    ("CGIMG_HTTP_SQLITE_LEDGER_ID", ""),
    ("CGIMG_HTTP_SQLITE_BATCH_ID", ""),
])
def test_readonly_factory_rejects_unsupported_or_incomplete_configuration(acceptance, monkeypatch, setting, value):
    monkeypatch.setenv(setting, value)
    with pytest.raises(RuntimeError, match="backend configuration|absolute directory"):
        http_api.application()
