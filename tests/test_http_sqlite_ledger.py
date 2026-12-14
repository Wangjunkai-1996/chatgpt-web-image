"""Use only new temporary ledgers and synthetic records."""
from contextlib import closing, contextmanager
from copy import copy
from dataclasses import replace
import multiprocessing as mp
import sqlite3
import stat
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from cgimg import http_accounts, http_managed, http_sqlite_ledger
from cgimg.http_accounts import ID_FIELD, MANAGED_FIELD
from cgimg.http_sqlite_ledger import SCHEMA_VERSION, LedgerBusy, LedgerUnavailable, SqliteLedger, initialize_isolated


def account(identifier, identity="shared"):
    return {ID_FIELD: identifier, "user_id": identity, "access_token": f"synthetic-{identifier}"}


def test_initialize_and_readonly_require_explicit_matching_identity(tmp_path):
    directory = tmp_path / "new"
    ledger = initialize_isolated(directory, "synthetic-batch")
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(ledger.path.stat().st_mode) == 0o600
    row = account("a")
    ledger.insert_account(row)
    reader = SqliteLedger.open_readonly(directory, ledger.identity)
    assert reader.get_account("a") == row
    assert reader.get_account("missing") is None
    with pytest.raises(LedgerUnavailable, match="read-only"):
        reader.insert_account(account("b"))
    with reader._transaction() as db:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("DELETE FROM accounts")
    with pytest.raises(FileExistsError):
        initialize_isolated(directory, "same-path")
    assert reader.get_account("a") == row
    for identity in (replace(ledger.identity, ledger_id="other"), replace(ledger.identity, batch_id="other"),
                     replace(ledger.identity, version=SCHEMA_VERSION + 1)):
        with pytest.raises(LedgerUnavailable, match="identity or schema"):
            SqliteLedger.open_readonly(directory, identity)
    missing = tmp_path / "missing"
    missing.mkdir()
    with pytest.raises(LedgerUnavailable):
        SqliteLedger.open_readonly(missing, ledger.identity)
    assert list(missing.iterdir()) == []
    with closing(sqlite3.connect(ledger.path)) as db:
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    with pytest.raises(LedgerUnavailable, match="schema"):
        reader.get_account("a")
    with pytest.raises(LedgerUnavailable, match="schema"):
        ledger.insert_account(account("b"))


def _reserve(ledger, identifier, barrier, result):
    barrier.wait(timeout=5)
    deadline = time.monotonic() + 2
    while True:
        try:
            result.put((identifier, ledger.reserve_identity(identifier)))
            return
        except LedgerBusy:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.005)


def test_cross_process_alias_conflict_and_stale_release(tmp_path):
    ledger = initialize_isolated(tmp_path / "new", "synthetic-batch")
    ledger.insert_account(account("first"))
    ledger.insert_account(account("second"))
    ledger.insert_account(account("independent", "independent"))
    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(2)
    with_queue = ctx.Queue()
    children = [ctx.Process(target=_reserve, args=(ledger, identifier, barrier, with_queue))
                for identifier in ("first", "second")]
    for child in children:
        child.start()
    try:
        outcomes = dict(with_queue.get(timeout=6) for _ in children)
        for child in children:
            child.join(timeout=2)
            assert child.exitcode == 0
    finally:
        for child in children:
            if child.is_alive():
                child.kill()
                child.join()
            child.close()
        with_queue.close()
    (owner, old_lease), = [(identifier, lease) for identifier, lease in outcomes.items() if lease is not None]
    (loser,), = [(identifier,) for identifier, lease in outcomes.items() if lease is None]
    with ledger._transaction() as db:
        assert db.execute("SELECT account_id FROM reservations").fetchall() == [(owner,)]
        assert db.execute("SELECT DISTINCT account_id FROM held_aliases").fetchall() == [(owner,)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert ledger.reserve_identity("independent") is not None
    assert ledger.release_reservation(owner, old_lease)
    current_lease = ledger.reserve_identity(owner)
    assert current_lease is not None and current_lease != old_lease
    assert not ledger.release_reservation(owner, old_lease)
    assert ledger.reserve_identity(loser) is None
    assert ledger.release_reservation(owner, current_lease)
    assert ledger.reserve_identity(loser) is not None


def test_writer_contention_keeps_readers_and_reports_busy(tmp_path):
    ledger = initialize_isolated(tmp_path / "new", "synthetic-batch")
    ledger.insert_account(account("a"))
    reader = SqliteLedger.open_readonly(ledger.path.parent, ledger.identity)
    with ledger._transaction(write=True) as db:
        db.execute("UPDATE accounts SET payload = json_set(payload, '$.last_quota', 0)")
        assert "last_quota" not in reader.get_account("a")
        with pytest.raises(LedgerBusy, match="local writer contention"):
            copy(ledger).reserve_identity("a")
    assert reader.get_account("a")["last_quota"] == 0
    assert ledger.reserve_identity("a") is not None


def test_writer_retries_start_if_short_contention_clears(tmp_path, monkeypatch):
    ledger = initialize_isolated(tmp_path / "new", "synthetic-batch")
    ledger.insert_account(account("a"))
    waits = []
    with closing(sqlite3.connect(ledger.path, isolation_level=None, timeout=0)) as rival:
        rival.execute("BEGIN IMMEDIATE")

        def release(delay):
            waits.append(delay)
            rival.commit()

        monkeypatch.setattr(http_sqlite_ledger, "time",
                            SimpleNamespace(monotonic=lambda: sum(waits), sleep=release))
        assert ledger.reserve_identity("a")
    assert len(waits) == 1


def test_writer_never_repeats_work_if_busy_after_entering(tmp_path, monkeypatch):
    ledger = initialize_isolated(tmp_path / "new", "synthetic-batch")
    ledger.insert_account(account("a"))
    monkeypatch.setattr(http_sqlite_ledger, "time", SimpleNamespace(
        monotonic=lambda: 0, sleep=lambda *_: pytest.fail("Unexpected retry after entering a transaction")))
    busy = sqlite3.OperationalError("synthetic statement failure")
    busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
    with pytest.raises(LedgerBusy), ledger._transaction(write=True) as db:
        db.execute("UPDATE accounts SET payload = json_set(payload, '$.last_quota', 0)")
        raise busy
    assert "last_quota" not in ledger.get_account("a")


def test_sqlite_full_rolls_back_the_update_and_reservation(tmp_path, monkeypatch):
    ledger = initialize_isolated(tmp_path / "new", "synthetic-batch")
    row = account("a")
    ledger.insert_account(row)
    connect = http_sqlite_ledger._connect

    @contextmanager
    def limited(path, *, writable):
        with connect(path, writable=writable) as db:
            if writable:
                pages, = db.execute("PRAGMA page_count").fetchone()
                db.execute(f"PRAGMA max_page_count={pages}")
            yield db

    monkeypatch.setattr(http_sqlite_ledger, "_connect", limited)
    with pytest.raises(LedgerUnavailable, match="ledger unavailable"), ledger._transaction(write=True) as db:
        db.execute("INSERT INTO reservations (account_id, lease_id) VALUES ('a', 'synthetic')")
        db.execute("UPDATE accounts SET payload = json_set(payload, '$.large_value', hex(zeroblob(2097152)))")
    assert ledger.get_account("a") == row
    with ledger._transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM reservations").fetchone() == (0,)


def test_reader_retries_before_exposing_snapshot(tmp_path, monkeypatch):
    ledger = initialize_isolated(tmp_path / "new", "synthetic-batch")
    row = account("a")
    ledger.insert_account(row)
    connect = http_sqlite_ledger._connect
    attempts, waits = [], []

    @contextmanager
    def busy_once(path, *, writable):
        assert not writable
        attempts.append(path)
        if len(attempts) == 1:
            busy = sqlite3.OperationalError("synthetic busy during WAL open")
            busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise busy
        with connect(path, writable=False) as db:
            yield db

    monkeypatch.setattr(http_sqlite_ledger, "_connect", busy_once)
    monkeypatch.setattr(http_sqlite_ledger, "time",
                        SimpleNamespace(monotonic=lambda: sum(waits), sleep=waits.append))
    assert ledger.get_account("a") == row
    assert len(attempts) == 2 and len(waits) == 1


def test_managed_source_unique_and_identity_alias_shared_with_regular_accounts(tmp_path, monkeypatch):
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path / "synthetic-json"))
    monkeypatch.delenv("CGIMG_HTTP_RELEASE_STATE", raising=False)
    http_managed.receive("source", 7, {
        "expected_target_instance": "target", "operation_id": str(uuid4()), "managed_revision": 1,
        "desired_state": "paused", "reason": "operator_pause", "permanent": False,
    }, b"s" * 32)
    managed_row, = http_accounts._read_all(migrate=False)
    managed_row[MANAGED_FIELD]["web_user_id"] = "shared"
    ledger = initialize_isolated(tmp_path / "new", "synthetic-batch")
    ledger.insert_account(managed_row)
    ledger.insert_account(account("regular"))
    assert ledger.get_account(managed_row[ID_FIELD]) == managed_row
    assert ledger.reserve_identity("regular") is not None
    assert ledger.reserve_identity(managed_row[ID_FIELD]) is None
    with pytest.raises(LedgerUnavailable):
        ledger.insert_account({**managed_row, ID_FIELD: "duplicate-source"})
    assert ledger.get_account("duplicate-source") is None
