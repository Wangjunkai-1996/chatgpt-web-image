from contextlib import closing
import json
import sqlite3
from threading import Event, Thread
from types import SimpleNamespace

import fcntl
import pytest

from cgimg import http_sqlite_ledger
from cgimg.http_accounts import ID_FIELD
from cgimg.http_release import ReleaseGate
from cgimg.http_sqlite_ledger import LedgerUnavailable, SqliteLedger, initialize_isolated


@pytest.fixture
def stores(tmp_path):
    permit = tmp_path / "release" / "state"
    permit.parent.mkdir(mode=0o700)
    json_file = tmp_path / "json" / "auth.json"
    json_file.parent.mkdir()
    json_file.write_text('{"version":2,"accounts":[]}')
    json_gate = ReleaseGate(permit, json_file)
    json_gate.transition("running", initialize=True)
    isolated = initialize_isolated(tmp_path / "sqlite", "test-batch")
    guarded = SqliteLedger.open_guarded(isolated.path.parent, isolated.identity, permit)
    sqlite_gate = ReleaseGate(permit, guarded.path, sqlite_identity=guarded.identity)
    target = {"backend": "sqlite", "path": str(isolated.path.resolve()),
              "ledger_id": isolated.identity.ledger_id, "batch_id": isolated.identity.batch_id,
              "schema_version": isolated.identity.version}
    return permit, json_gate, guarded, sqlite_gate, target


def _replace(permit, target, mode):
    new = permit.with_name("test-permit")
    new.write_text(json.dumps({"version": 2, "target": target, "mode": mode, "revision": mode}))
    new.replace(permit)


def test_only_the_permitted_version_and_identity_can_write(stores):
    permit, json_gate, guarded, sqlite_gate, target = stores
    row = {ID_FIELD: "fixture"}
    with json_gate.write():
        pass
    with pytest.raises(LedgerUnavailable, match="frozen"):
        guarded.insert_account(row)
    for altered in ({"ledger_id": "wrong"}, {"batch_id": "wrong"}, {"schema_version": True},
                    {"path": str(json_gate.ledger)}, {"backend": "json"}):
        _replace(permit, {**target, **altered}, "running")
        with pytest.raises(LedgerUnavailable, match="frozen"):
            guarded.insert_account(row)
    _replace(permit, target, "running")
    with json_gate.enter() as accepted:
        assert not accepted
    with pytest.raises(ValueError, match="offline cutover"):
        sqlite_gate.transition("running", initialize=True)
    guarded.insert_account(row)
    _replace(permit, target, "frozen")
    assert guarded.get_account("fixture") == row
    with pytest.raises(LedgerUnavailable, match="frozen"):
        guarded.insert_account({ID_FIELD: "second"})


def test_permit_lock_spans_the_sqlite_commit(stores):
    permit, json_gate, guarded, _, target = stores
    _replace(permit, target, "running")
    started, release, freeze_started, frozen = Event(), Event(), Event(), Event()
    observed = []

    def writer():
        with guarded._transaction(write=True) as db:
            db.execute("INSERT INTO accounts (payload) VALUES (?)", (json.dumps({ID_FIELD: "committed"}),))
            started.set()
            assert release.wait(3)

    def freeze():
        freeze_started.set()
        with json_gate._locked(fcntl.LOCK_EX):
            _replace(permit, target, "frozen")
            observed.append(guarded.get_account("committed"))
        frozen.set()

    writer_thread, freezer_thread = Thread(target=writer), Thread(target=freeze)
    writer_thread.start()
    try:
        assert started.wait(3)
        freezer_thread.start()
        assert freeze_started.wait(3)
        assert not frozen.wait(0.05)
    finally:
        release.set()
        writer_thread.join(3)
        if freezer_thread.ident is not None:
            freezer_thread.join(3)
    assert frozen.is_set()
    assert observed == [{ID_FIELD: "committed"}]
    with pytest.raises(LedgerUnavailable, match="frozen"):
        guarded.insert_account({ID_FIELD: "late"})


def test_busy_writer_rechecks_permit_after_waiting(stores, monkeypatch):
    permit, _, guarded, gate, target = stores
    _replace(permit, target, "running")
    with closing(sqlite3.connect(guarded.path, isolation_level=None, timeout=0)) as rival:
        rival.execute("BEGIN IMMEDIATE")

        def freeze(_delay):
            with gate.lock_path.open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                _replace(permit, target, "frozen")
            rival.commit()

        monkeypatch.setattr(http_sqlite_ledger, "time", SimpleNamespace(monotonic=lambda: 0, sleep=freeze))
        with pytest.raises(LedgerUnavailable, match="frozen"):
            guarded.insert_account({ID_FIELD: "late"})
    assert guarded.get_account("late") is None


def test_drain_admission_does_not_cross_targets(stores):
    permit, json_gate, guarded, sqlite_gate, target = stores
    with json_gate.enter() as accepted:
        assert accepted
        _replace(permit, target, "draining")
        with pytest.raises(LedgerUnavailable, match="frozen"):
            guarded.insert_account({ID_FIELD: "wrong-scope"})
    _replace(permit, target, "running")
    with sqlite_gate.enter() as accepted:
        assert accepted
        _replace(permit, target, "draining")
        guarded.insert_account({ID_FIELD: "admitted"})
    with pytest.raises(LedgerUnavailable, match="frozen"):
        guarded.insert_account({ID_FIELD: "unadmitted"})
