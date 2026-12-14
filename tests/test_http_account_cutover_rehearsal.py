"""Exercise the SQLite cutover and same-ledger recovery with real worker processes."""
import base64
from hashlib import sha256
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from cgimg import http_api
from cgimg.http_account_cutover import authorize_cutover
from cgimg.http_account_import import import_isolated_snapshot
from cgimg.http_accounts import ID_FIELD
from cgimg.http_managed_schema import M
from cgimg.http_sqlite_backup import backup_ledger
from cgimg.http_sqlite_generation import generation_status, pending_generations
from cgimg.http_sqlite_ledger import LedgerIdentity, SqliteLedger
from cgimg.http_sqlite_rollback_permit import authorize_same_ledger, freeze_same_ledger
from cgimg.http_sqlite_snapshot_verify import frozen_state_sha256
from tests.test_http_account_export import _managed_row
from tests.test_http_api import HEADERS, post
from tests.test_http_image_output import image_bytes
from tests.test_http_release_control import command, release_env  # noqa: F401
from tests.test_http_sqlite_worker_integration import LOCAL_UPSTREAM


def test_cutover_and_resume_with_live_sqlite_worker(release_env, tmp_path, monkeypatch):
    permit, source = release_env
    with monkeypatch.context() as setup:
        managed, _ = _managed_row(tmp_path, setup)
    ordinary = {ID_FIELD: "ordinary", "access_token": "synthetic-replacement"}
    source.write_text(json.dumps({"version": 2, "accounts": [managed, ordinary]}))
    original = source.read_bytes()
    directory = permit.parent.parent / "sqlite"
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_BACKEND", "json")
    monkeypatch.setenv("CGIMG_HTTP_MAINTENANCE_ENABLED", "0")
    for key in ("CGIMG_HTTP_SQLITE_DIR", "CGIMG_HTTP_SQLITE_LEDGER_ID", "CGIMG_HTTP_SQLITE_BATCH_ID"):
        monkeypatch.delenv(key, raising=False)
    command("initialize")

    timings = {}
    started = time.monotonic()
    with TestClient(http_api.application()) as old:
        drain = command("drain")
        assert drain["can_freeze"]
        assert post(old).json()["error"]["code"] == "service_maintenance"
        frozen_json = command("freeze", drain["revision"])
    timings["json_freeze_and_stop"] = time.monotonic() - started

    started = time.monotonic()
    imported = import_isolated_snapshot(source, directory, expected_sha256=sha256(original).hexdigest(),
                                        batch_id="isolated-cutover-rehearsal")
    identity = LedgerIdentity(imported["ledger_id"], imported["batch_id"], imported["schema_version"])
    ledger = SqliteLedger.open_guarded(directory, identity, permit)
    accepted_digest = frozen_state_sha256(ledger)
    assert ledger.get_account(managed[ID_FIELD]) == managed
    assert ledger.get_account(ordinary[ID_FIELD]) == ordinary
    timings["import_and_verify"] = time.monotonic() - started

    started = time.monotonic()
    with monkeypatch.context() as readonly:
        readonly.setenv("CGIMG_HTTP_ACCOUNT_BACKEND", "sqlite-readonly")
        readonly.setenv("CGIMG_HTTP_SQLITE_DIR", str(directory))
        readonly.setenv("CGIMG_HTTP_SQLITE_LEDGER_ID", identity.ledger_id)
        readonly.setenv("CGIMG_HTTP_SQLITE_BATCH_ID", identity.batch_id)
        with TestClient(http_api.application()) as acceptance:
            assert acceptance.get("/healthz").status_code == 200
            assert post(acceptance).json()["error"]["code"] == "service_maintenance"
    assert frozen_state_sha256(ledger) == accepted_digest
    timings["readonly_acceptance"] = time.monotonic() - started

    started = time.monotonic()
    authorize_cutover(source, directory, identity, permit, expected_frozen_revision=frozen_json["revision"],
                      expected_sha256=imported["sha256"], expected_state_sha256=accepted_digest)
    timings["publish_sqlite_permit"] = time.monotonic() - started

    (tmp_path / "sitecustomize.py").write_text(LOCAL_UPSTREAM)
    paths = [str(tmp_path), os.environ.get("PYTHONPATH")]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, paths)))
    sends = tmp_path / "sends"
    monkeypatch.setenv("CGIMG_TEST_SENDS", str(sends))
    monkeypatch.setenv("CGIMG_TEST_UPSTREAM", "delivered")
    image = base64.b64encode(image_bytes()).decode("ascii")
    monkeypatch.setenv("CGIMG_TEST_IMAGE", image)
    flags = ("--sqlite-dir", str(directory), "--ledger-id", identity.ledger_id, "--batch", identity.batch_id,
             "--schema-version", str(identity.version))

    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_BACKEND", "sqlite")
    monkeypatch.setenv("CGIMG_HTTP_SQLITE_DIR", str(directory))
    monkeypatch.setenv("CGIMG_HTTP_SQLITE_LEDGER_ID", identity.ledger_id)
    monkeypatch.setenv("CGIMG_HTTP_SQLITE_BATCH_ID", identity.batch_id)

    started = time.monotonic()
    with TestClient(http_api.application()) as active:
        with pytest.raises(RuntimeError, match="Another HTTP release controller is active"):
            with TestClient(http_api.application()):
                pytest.fail("A second writer entered the SQLite lifespan")
        assert active.get("/readyz", headers=HEADERS).json()["accounts"] == 2
        delivered = post(active)
        assert delivered.status_code == 200 and delivered.json()["data"][0]["b64_json"] == image
        assert ledger.get_account(managed[ID_FIELD])[M]["quota_remaining"] == 2
        monkeypatch.setenv("CGIMG_TEST_UPSTREAM", "crash")
        assert post(active).status_code == 502
        hold, = pending_generations(ledger)
        state = generation_status(ledger, hold)
        assert hold.account_id == managed[ID_FIELD]
        assert state.submit_intent_at is not None and state.outcome is None
        timings["generation_and_interruption"] = time.monotonic() - started

        started = time.monotonic()
        drained = command("drain", *flags)
        assert drained["drain_complete"] and drained["ledger"]["generation_reservations"] == 1
        assert post(active).json()["error"]["code"] == "service_maintenance"
    timings["sqlite_drain_and_stop"] = time.monotonic() - started

    started = time.monotonic()
    frozen = freeze_same_ledger(directory, identity, permit, expected_draining_revision=drained["revision"])
    backup = backup_ledger(ledger, directory.parent / "frozen-backup")
    frozen_digest = frozen_state_sha256(backup)
    assert frozen_state_sha256(ledger) == frozen_digest
    assert pending_generations(backup) == [hold] and generation_status(backup, hold) == state
    timings["freeze_backup_and_verify"] = time.monotonic() - started

    started = time.monotonic()
    authorize_same_ledger(directory, identity, permit, expected_frozen_revision=frozen["revision"],
                          expected_state_sha256=frozen_digest)
    monkeypatch.setenv("CGIMG_TEST_UPSTREAM", "delivered")
    with TestClient(http_api.application()) as restored:
        assert restored.get("/readyz", headers=HEADERS).json()["accounts"] == 1
        assert post(restored).status_code == 200
    timings["resume_generate_and_stop"] = time.monotonic() - started
    assert generation_status(ledger, hold) == state
    assert pending_generations(ledger) == [hold]
    assert ledger.get_account(managed[ID_FIELD])[M]["successful_images_total"] == 72
    assert ledger.get_account(managed[ID_FIELD])[M]["quota_remaining"] == 2
    assert sends.read_text().splitlines() == ["send"] * 3
    assert source.read_bytes() == original
    print(json.dumps({name: round(seconds * 1000, 1) for name, seconds in timings.items()}, sort_keys=True))
