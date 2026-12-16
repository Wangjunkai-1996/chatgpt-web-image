from contextlib import closing
import fcntl
import json
import sqlite3
import time

import pytest

from cgimg import http_sqlite_inventory_cutover as cutover
from cgimg.http_managed_schema import M
from cgimg.http_release import ReleaseGate
from cgimg.http_sqlite_generation import claim_generation
from cgimg.http_sqlite_ledger import LedgerIdentity, SqliteLedger, _connect, initialize_isolated
from cgimg.http_sqlite_rollback_permit import authorize_same_ledger
from cgimg.http_inventory_maintenance import prepare_sqlite_copy
from tests.test_http_inventory_revision import _ready_row


def _as_v11(directory, ledger, managed_row):
    path = ledger.path
    with closing(sqlite3.connect(path, isolation_level=None, timeout=0)) as db:
        triggers = [row[0] for row in db.execute(
            "SELECT name FROM sqlite_schema WHERE type='trigger' AND name LIKE 'inventory_%'")]
        for name in triggers:
            db.execute('DROP TRIGGER "' + name.replace('"', '""') + '"')
        for table in ("inventory_rows", "inventory_sources", "inventory_epoch"):
            db.execute(f'DROP TABLE "{table}"')
        db.execute("PRAGMA user_version=11")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return LedgerIdentity(ledger.identity.ledger_id, ledger.identity.batch_id, 11)


def _backup(source_directory, backup_directory):
    backup_directory.mkdir(mode=0o700)
    source = source_directory / "accounts.sqlite3"
    target = backup_directory / "accounts.sqlite3"
    with closing(sqlite3.connect(source, isolation_level=None, timeout=0)) as old, \
            closing(sqlite3.connect(target, isolation_level=None, timeout=0)) as new:
        old.backup(new)
        new.execute("PRAGMA journal_mode=WAL")
        new.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _permit(path, directory, identity, revision="frozen-v11"):
    gate = ReleaseGate(path, directory / "accounts.sqlite3", sqlite_identity=identity)
    gate.lock_path.touch(mode=0o600)
    with gate.instance():
        pass
    record = {"version": 2, "target": gate._target, "mode": "frozen", "revision": revision}
    with gate._locked(fcntl.LOCK_EX):
        gate._publish_locked(record)
    return gate


@pytest.fixture
def migration(tmp_path):
    source_directory = tmp_path / "source"
    ledger = initialize_isolated(source_directory, "inventory-upgrade")
    now = time.time()
    managed = _ready_row(7, now)
    managed[M].pop("usage_revision", None)
    managed[M].update(quota_remaining=None, usage_balance_uncertain=True,
                      successful_images_total=4, recent_usage=[
                          {"seq": 4, "at": "2026-12-16T00:00:00Z", "outcome": "failure",
                           "charge": "unknown", "stage": "poll", "code": "upstream_timeout"},
                      ])
    ledger.insert_account(managed)
    ledger.insert_account({"_cgimg_http_id": "ordinary", "access_token": "synthetic"})
    with ledger._transaction(write=True) as db:
        db.execute("INSERT INTO reservations (account_id, lease_id, historical_seq) VALUES (?, ?, ?)",
                   (managed["_cgimg_http_id"], "held-lease", 4))
        db.execute("INSERT INTO held_aliases (alias, account_id) VALUES (?, ?)",
                   ("history-alias", managed["_cgimg_http_id"]))
    attempt = claim_generation(ledger, "ordinary", now + 120, clock=lambda: now)
    assert attempt is not None
    old_identity = _as_v11(source_directory, ledger, managed)

    backup_directory = tmp_path / "backup"
    _backup(source_directory, backup_directory)
    old_permit = tmp_path / "release" / "state-v11.json"
    old_permit.parent.mkdir(mode=0o700)
    old_gate = _permit(old_permit, source_directory, old_identity)
    source_digest = cutover.state_sha256(backup_directory, old_identity)
    candidate_directory = tmp_path / "candidate"
    new_identity = prepare_sqlite_copy(
        backup_directory, candidate_directory, expected_identity=old_identity)
    candidate_digest = cutover.state_sha256(candidate_directory, new_identity)
    new_permit = old_permit.with_name("state-v12.json")
    return {
        "source": source_directory, "backup": backup_directory, "candidate": candidate_directory,
        "old_identity": old_identity, "new_identity": new_identity, "old_permit": old_permit,
        "new_permit": new_permit, "old_gate": old_gate, "revision": "frozen-v11",
        "source_digest": source_digest, "candidate_digest": candidate_digest, "attempt": attempt,
        "managed_account_id": managed["_cgimg_http_id"],
    }


def _authorize(migration, **changes):
    values = {
        "expected_frozen_revision": migration["revision"],
        "expected_source_state_sha256": migration["source_digest"],
        "expected_candidate_state_sha256": migration["candidate_digest"],
    }
    values.update(changes)
    return cutover.authorize_inventory_cutover(
        migration["source"], migration["backup"], migration["candidate"],
        migration["old_identity"], migration["new_identity"], migration["old_permit"],
        migration["new_permit"], **values)


def test_cutover_preserves_all_v11_rows_and_stages_v12_permit_frozen(migration):
    result = _authorize(migration)
    assert result["mode"] == "frozen"
    assert result["old_ledger_id"] == migration["old_identity"].ledger_id
    assert result["new_ledger_id"] == migration["new_identity"].ledger_id
    assert json.loads(migration["old_permit"].read_text())["mode"] == "frozen"
    new_state = json.loads(migration["new_permit"].read_text())
    assert new_state["mode"] == "frozen"
    assert new_state["target"]["schema_version"] == 12

    candidate = SqliteLedger.open_readonly(migration["candidate"], migration["new_identity"])
    with candidate._transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM generation_attempts").fetchone() == (1,)
        assert db.execute("SELECT account_id, historical_seq FROM reservations WHERE historical_seq IS NOT NULL"
                          ).fetchall() == [(migration["managed_account_id"], 4)]
        assert db.execute("SELECT COUNT(*) FROM inventory_rows").fetchone() == (1,)

    authorized = authorize_same_ledger(
        migration["candidate"], migration["new_identity"], migration["new_permit"],
        expected_frozen_revision=result["revision"],
        expected_state_sha256=migration["candidate_digest"])
    assert authorized["mode"] == "running"
    writer = SqliteLedger.open_guarded(
        migration["candidate"], migration["new_identity"], migration["new_permit"])
    writer.insert_account({"_cgimg_http_id": "after-cutover", "access_token": "synthetic"})
    assert writer.get_account("after-cutover") is not None


@pytest.mark.parametrize("change,blocker", [
    ({"expected_frozen_revision": "stale"}, "old_sqlite_permit_not_frozen"),
    ({"expected_source_state_sha256": "0" * 64}, "frozen_source_backup_mismatch"),
    ({"expected_candidate_state_sha256": "0" * 64}, "candidate_state_mismatch"),
])
def test_cutover_refuses_stale_or_mismatched_evidence_without_creating_permit(migration, change, blocker):
    with pytest.raises(cutover.InventoryCutoverError, match=blocker):
        _authorize(migration, **change)
    assert not migration["new_permit"].exists()
    assert json.loads(migration["old_permit"].read_text())["mode"] == "frozen"


def test_cutover_rejects_candidate_data_changed_after_preparation(migration):
    path = migration["candidate"] / "accounts.sqlite3"
    with closing(sqlite3.connect(path, isolation_level=None, timeout=0)) as db:
        db.create_function("inventory_account_write", 2, lambda *_: None)
        db.execute("UPDATE accounts SET payload=json_set(payload, '$.access_token', 'tampered')"
                   " WHERE id=?", (migration["managed_account_id"],))
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    migration["candidate_digest"] = cutover.state_sha256(
        migration["candidate"], migration["new_identity"])
    with pytest.raises(cutover.InventoryCutoverError, match="sqlite_inventory_data_mismatch"):
        _authorize(migration)
    assert not migration["new_permit"].exists()
