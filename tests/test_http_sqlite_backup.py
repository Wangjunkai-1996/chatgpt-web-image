from contextlib import closing
import sqlite3
import stat

import pytest

from cgimg.http_accounts import ID_FIELD
from cgimg.http_managed_outcome import UpstreamIssue
from cgimg.http_sqlite_backup import backup_ledger
from cgimg.http_sqlite_generation import (
    claim_generation, finish_generation, generation_status, pending_generations,
    record_generation_debit, record_generation_rejection, record_submit_intent,
)
from cgimg.http_sqlite_ledger import LedgerUnavailable, initialize_isolated


def test_backup_includes_committed_wal_and_is_independent(tmp_path):
    source = initialize_isolated(tmp_path / "source", "synthetic-batch")
    row = {ID_FIELD: "account", "user_id": "synthetic"}
    destination = tmp_path / "backup"
    with closing(sqlite3.connect(source.path)) as keeper:
        keeper.execute("BEGIN")
        assert keeper.execute("SELECT count(*) FROM accounts").fetchone() == (0,)
        source.insert_account(row)
        lease = source.reserve_identity(row[ID_FIELD])
        assert lease
        # The older read transaction pins the main file behind the committed WAL.
        wal = source.path.with_name(source.path.name + "-wal")
        assert wal.stat().st_size > 0

        backup = backup_ledger(source, destination)
        assert backup.get_account(row[ID_FIELD]) == row
        assert backup.identity == source.identity
        assert stat.S_IMODE(backup.path.stat().st_mode) == 0o600
        assert stat.S_IMODE(destination.stat().st_mode) == 0o700
        assert source.release_reservation(row[ID_FIELD], lease)
        with backup._transaction() as db:
            assert db.execute("SELECT lease_id FROM reservations").fetchone() == (lease,)
        with pytest.raises(FileExistsError):
            backup_ledger(source, destination)
        with pytest.raises(LedgerUnavailable, match="read-only"):
            backup.release_reservation(row[ID_FIELD], lease)


def test_backup_does_not_publish_broken_foreign_keys(tmp_path):
    source = initialize_isolated(tmp_path / "source", "synthetic-batch")
    with closing(sqlite3.connect(source.path)) as db, db:
        db.execute("PRAGMA foreign_keys=OFF")
        # Corruption is deliberate. Normal raw SQL writers have no revision hook.
        db.create_function("inventory_dependency_write", 2, lambda *_: None)
        db.execute("INSERT INTO reservations (account_id, lease_id) VALUES ('missing', 'synthetic-lease')")
    destination = tmp_path / "rejected"
    with pytest.raises(LedgerUnavailable, match="integrity"):
        backup_ledger(source, destination)
    assert not (destination / source.path.name).exists()


def test_backup_preserves_delivery_and_unknown_submission(tmp_path):
    source = initialize_isolated(tmp_path / "source", "synthetic-batch")
    attempts = {}
    for account_id in ("delivered", "rejected", "unknown"):
        source.insert_account({
            ID_FIELD: account_id, "user_id": account_id, "access_token": f"synthetic-{account_id}",
        })
        attempt = claim_generation(source, account_id, 200, clock=lambda: 100)
        assert record_submit_intent(source, attempt, clock=lambda: 110)
        attempts[account_id] = attempt
    assert record_generation_debit(source, attempts["delivered"], clock=lambda: 115)
    issue = UpstreamIssue("rate_limit", "generate", "web_generation", "quota_exhausted", 429)
    assert record_generation_rejection(source, attempts["rejected"], issue,
                                       rejected_submit=True, clock=lambda: 115)
    assert finish_generation(source, attempts["delivered"], "used", worker_exited=True,
                             delivered=True, clock=lambda: 120)
    assert finish_generation(source, attempts["rejected"], "rejected", worker_exited=True,
                             clock=lambda: 120)

    backup = backup_ledger(source, tmp_path / "backup")
    assert pending_generations(backup) == [attempts["unknown"]]
    for attempt in attempts.values():
        assert generation_status(backup, attempt) == generation_status(source, attempt)
    with backup._transaction() as db:
        assert db.execute("SELECT DISTINCT account_id FROM held_aliases").fetchall() == [("unknown",)]
