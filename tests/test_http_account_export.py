"""Exercise offline rollback using only synthetic ledgers and credentials."""
from contextlib import closing
from hashlib import sha256
import json
import sqlite3
import stat
import time
from uuid import uuid4

import pytest

from cgimg import http_account_export as exporter, http_accounts, http_managed
from cgimg.http_account_import import import_isolated_snapshot
from cgimg.http_account_proof import Proof
from cgimg.http_accounts import ID_FIELD, MANAGED_FIELD
from cgimg.http_managed_schema import timestamp
from cgimg.http_sqlite_backup import backup_ledger
from cgimg.http_sqlite_generation import (
    claim_generation, finish_generation, generation_status, pending_generations,
    record_generation_debit, record_submit_intent,
)
from cgimg.http_sqlite_ledger import LedgerIdentity, SqliteLedger, initialize_isolated


def _managed_row(tmp_path, monkeypatch):
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path / "synthetic-json"))
    monkeypatch.delenv("CGIMG_HTTP_RELEASE_STATE", raising=False)
    http_managed.receive("synthetic-source", 7, {
        "expected_target_instance": "synthetic-target", "operation_id": str(uuid4()),
        "managed_revision": 1, "desired_state": "active", "reason": "enroll", "permanent": False,
        "credentials": {"expected_email": "synthetic@example.test", "access_token": "synthetic-access",
                        "refresh_token": "synthetic-refresh"},
    }, b"s" * 32)
    work = http_managed.claim_maintenance()
    now = int(time.time())
    http_managed.complete_validation(work, Proof("synthetic-id", "synthetic@example.test", "personal", 3,
                                                timestamp(now + 60), 5))
    row, = http_accounts._read_all(migrate=False)
    when = timestamp(now - 1)
    row[MANAGED_FIELD].update(
        successful_images_through_seq=80, successful_images_total=70, usage_revision=90, last_used_at=when,
        recent_usage=[{"seq": 85, "at": when, "outcome": "success", "charge": "used"}],
    )
    return row, now


def _import(source, directory, batch_id):
    report = import_isolated_snapshot(source, directory, expected_sha256=sha256(source.read_bytes()).hexdigest(),
                                      batch_id=batch_id)
    identity = LedgerIdentity(report["ledger_id"], report["batch_id"], report["schema_version"])
    return SqliteLedger.open_readonly(directory, identity)


def test_export_preserves_full_v2_payload_and_existing_reader_can_reopen_it(tmp_path, monkeypatch):
    managed, now = _managed_row(tmp_path, monkeypatch)
    rows = [{ID_FIELD: "ordinary-z", "access_token": "synthetic-access", "user_id": "synthetic-id",
             "extension": [None, False, 0, 0.0, {"label": "账号"}]},
            managed, {ID_FIELD: "ordinary-a", "access_token": "synthetic-access", "user_id": "synthetic-id",
                      "last_quota": 0, "restore_at": None}]
    source = tmp_path / "source.json"
    source.write_text(json.dumps({"version": 2, "accounts": rows}))
    source_content = source.read_bytes()
    ledger = _import(source, tmp_path / "first-ledger", "first")
    directory = tmp_path / "rollback-json"
    directory.mkdir(mode=0o700)
    target = directory / "auth.json"
    report = exporter.export_isolated_snapshot(ledger, target, now=now)
    assert report["ready"] and report["format"] == "v2"
    assert report["schema_version"] == ledger.identity.version and report["ledger_id"] == ledger.identity.ledger_id
    assert report["batch_id"] == "first" and report["sha256"] == sha256(target.read_bytes()).hexdigest()
    assert report["counts"]["historical_successful_images"] == 71
    assert report["counts"]["historical_usage_events"] == 1 and report["counts"]["accounts"] == 3
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert set(directory.iterdir()) == {target} and source.read_bytes() == source_content
    for secret in ("synthetic-source", "synthetic-access", "synthetic-refresh", "synthetic-id", "ordinary-z",
                   "synthetic@example.test", str(source), str(target)):
        assert secret not in json.dumps(report)

    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(directory))
    assert json.dumps(http_accounts._read_all(migrate=False, missing_ok=False)) == json.dumps(rows)
    second = _import(target, tmp_path / "second-ledger", "second")
    with ledger._transaction() as first_db, second._transaction() as second_db:
        for query in ("SELECT id, payload FROM accounts ORDER BY ordinal",
                      "SELECT account_id, alias FROM aliases ORDER BY account_id, alias"):
            assert first_db.execute(query).fetchall() == second_db.execute(query).fetchall()


@pytest.fixture
def ledger(tmp_path):
    ledger = initialize_isolated(tmp_path / "ledger", "synthetic")
    ledger.insert_account({ID_FIELD: "ordinary", "access_token": "synthetic-access"})
    return ledger


def _blocked(ledger, tmp_path, reason):
    target = tmp_path / "auth.json"
    with pytest.raises(exporter.SnapshotExportError) as error:
        exporter.export_isolated_snapshot(ledger, target)
    assert str(error.value) == reason
    assert not target.exists() and not list(tmp_path.glob(".cgimg-export-*"))


def test_export_refuses_an_ordinary_reservation(ledger, tmp_path):
    assert ledger.reserve_identity("ordinary")
    _blocked(ledger, tmp_path, "unrepresentable_sqlite_state:held_aliases,reservations")


def test_export_refuses_mismatched_managed_usage_revision(ledger, tmp_path, monkeypatch):
    row, _ = _managed_row(tmp_path, monkeypatch)
    ledger.insert_account(row)
    with ledger._transaction(write=True) as db:
        db.execute("UPDATE inventory_rows SET usage_revision = usage_revision + 1")
    _blocked(ledger, tmp_path, "managed_inventory_revision_unavailable")


def test_export_refuses_pending_intent_and_settled_attempt_history(ledger, tmp_path):
    attempt = claim_generation(ledger, "ordinary", 20, clock=lambda: 1)
    assert record_submit_intent(ledger, attempt, clock=lambda: 2)
    _blocked(ledger, tmp_path, "unrepresentable_sqlite_state:generation_attempts,held_aliases,reservations")
    assert record_generation_debit(ledger, attempt, clock=lambda: 3)
    assert finish_generation(ledger, attempt, "used", worker_exited=True, delivered=True, clock=lambda: 3)
    _blocked(ledger, tmp_path, "unrepresentable_sqlite_state:generation_attempts,managed_generation_evidence")


def test_export_refuses_confirmed_managed_evidence_after_success(ledger, tmp_path, monkeypatch):
    row, now = _managed_row(tmp_path, monkeypatch)
    ledger.insert_account(row)
    attempt = claim_generation(ledger, row[ID_FIELD], now + 20, clock=lambda: now + 1)
    assert record_submit_intent(ledger, attempt, clock=lambda: now + 2)
    assert record_generation_debit(ledger, attempt, clock=lambda: now + 3)
    _blocked(ledger, tmp_path, "unrepresentable_sqlite_state:generation_attempts,held_aliases,"
                              "managed_generation_evidence,reservations")
    backup = backup_ledger(ledger, tmp_path / "frozen-backup")
    assert pending_generations(backup) == [attempt]
    assert generation_status(backup, attempt) == generation_status(ledger, attempt)
    assert backup.get_account(row[ID_FIELD]) == ledger.get_account(row[ID_FIELD])
    assert finish_generation(ledger, attempt, "used", worker_exited=True, delivered=True, clock=lambda: now + 4)
    _blocked(ledger, tmp_path, "unrepresentable_sqlite_state:generation_attempts,managed_generation_evidence")
    assert ledger.get_account(row[ID_FIELD])[MANAGED_FIELD]["quota_remaining"] == 2


@pytest.mark.parametrize(("change", "reason"), [
    ("DELETE FROM aliases", "account_alias_mismatch"),
    ("CREATE TABLE extra(payload TEXT)", "unsupported_ledger_tables"),
    ("DROP TABLE managed_generation_evidence", "unsupported_ledger_tables"),
    ("ALTER TABLE accounts ADD COLUMN extra TEXT", "unsupported_ledger_columns"),
    ("UPDATE accounts SET payload = json_set(payload, '$.invalid_float', 1e999)", "isolated_export_failed"),
    (r"""UPDATE accounts SET payload = json_set(payload, '$.invalid_unicode', json('"\ud800"'))""",
     "invalid_snapshot_json"),
    ("INSERT INTO aliases VALUES ('missing', 'synthetic')", "ledger_integrity_failed"),
])
def test_export_refuses_unsupported_or_corrupted_ledger(ledger, tmp_path, change, reason):
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.create_function("inventory_account_write", 2, lambda *_: None)
        db.create_function("inventory_dependency_write", 2, lambda *_: None)
        db.execute(change)
    _blocked(ledger, tmp_path, reason)


@pytest.mark.parametrize("during_export", [False, True])
def test_export_preserves_original_target_on_collision(ledger, tmp_path, monkeypatch, during_export):
    target = tmp_path / "auth.json"
    inspect = exporter._inspect_snapshot

    def create_racing_target(snapshot, now):
        report = inspect(snapshot, now)
        target.write_text("preserve this")
        return report

    if during_export:
        monkeypatch.setattr(exporter, "_inspect_snapshot", create_racing_target)
    else:
        target.write_text("preserve this")
    with pytest.raises(exporter.SnapshotExportError, match="^target_exists$"):
        exporter.export_isolated_snapshot(ledger, target)
    assert target.read_text() == "preserve this" and not list(tmp_path.glob(".cgimg-export-*"))


def test_export_cleans_up_when_directory_sync_fails(ledger, tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("synthetic sensitive error")

    monkeypatch.setattr(exporter, "_sync", fail)
    _blocked(ledger, tmp_path, "isolated_export_failed")
