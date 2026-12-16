"""Verify managed receipt versions against isolated, synthetic stores."""
from contextlib import closing
from functools import partial
import json
import re
import sqlite3
import time
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cgimg import http_accounts as store, http_managed as managed, http_sqlite_readonly
from cgimg.http_inventory_json import FIELD
from cgimg.http_inventory_maintenance import prepare_sqlite_copy
from cgimg.http_inventory_sqlite import SCHEMA as INVENTORY_SCHEMA
from cgimg.http_managed_schema import L, M, timestamp
from cgimg.http_management_api import Settings, mount
from cgimg.http_sqlite_admin import receive as sqlite_receive
from cgimg.http_sqlite_backup import backup_ledger
from cgimg.http_sqlite_ledger import LedgerIdentity, LedgerUnavailable, SqliteLedger, initialize_isolated
from cgimg.http_sqlite_readonly import query as sqlite_query
from cgimg.http_sqlite_schema import SCHEMA, SCHEMA_VERSION
from tests.test_http_managed import DIGEST, command, without_as_of

SOURCE = "auth-test"


def _epoch(response):
    match = re.fullmatch(r"([0-9a-f]{32}):([1-9][0-9]*)", response["inventory_revision"])
    assert match
    return match[1], int(match[2])


def _ready_row(account, now):
    row, _ = managed._apply_command(SOURCE, account, None, command(), "a" * 64, now)
    row.update(access_token=f"synthetic-access-{account}", refresh_token=f"synthetic-refresh-{account}",
               user_id=f"user-{account}")
    m = row[M]
    m.pop("pending")
    m.update(state="ready", active_revision=1, credential_revision=1, web_user_id=f"user-{account}",
             workspace_id=f"workspace-{account}", plan_type="free", quota_remaining=5, quota_total=5,
             quota_reset_at=timestamp(now + 3600), next_check_at=timestamp(now + 1800))
    return row


def _save_json(rows):
    with store._locked():
        store._save_all(rows)


@pytest.fixture(params=("json", "sqlite"))
def backend(request, monkeypatch, tmp_path):
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path / "json"))
    return None if request.param == "json" else initialize_isolated(tmp_path / "ledger", "inventory-test")


def _query(ledger, account=None, after=0, size=100):
    return (managed.query(SOURCE, account, after, size) if ledger is None
            else sqlite_query(ledger, SOURCE, account, after, size))


def _insert(ledger, rows):
    if ledger is not None:
        with ledger._transaction(write=True) as db:
            db.executemany("INSERT INTO accounts (payload) VALUES (?)", ((json.dumps(row),) for row in rows))
    else:
        _save_json([*store._read_all(), *rows])


def _update(ledger, identifier, **fields):
    if ledger is not None:
        with ledger._transaction(write=True) as db:
            payload, = db.execute("SELECT payload FROM accounts WHERE id = ?", (identifier,)).fetchone()
            row = json.loads(payload)
            row[M].update(fields)
            db.execute("UPDATE accounts SET payload = ? WHERE id = ?", (json.dumps(row), identifier))
    else:
        rows = store._read_all()
        store._find(rows, identifier)[1][M].update(fields)
        _save_json(rows)


@pytest.mark.parametrize("size", (1154, 2308))
def test_usage_updates_do_not_break_multi_page_inventory(backend, size):
    rows = [_ready_row(account, time.time()) for account in range(1, size + 1)]
    _insert(backend, rows)
    app = FastAPI()
    settings = Settings("m" * 32, SOURCE, "image-test", None)
    query_accounts = partial(sqlite_query, backend) if backend else managed.query
    mount(app, settings, "p" * 32, None, query=query_accounts)
    client = TestClient(app, headers={"Authorization": "Bearer " + settings.key})
    started = time.monotonic()
    revision = first_snapshot = None
    cursor = 0
    collected = []
    pages = 0
    while cursor is not None:
        result = client.get("/internal/accounts", params={"source_instance": SOURCE, "limit": 25,
                                                           "after_account_id": cursor})
        assert result.status_code == 200
        page = result.json()
        assert page["target_instance"] == settings.target
        pages += 1
        if revision is None:
            revision = page["inventory_revision"]
            first_snapshot = page["snapshot_revision"]
        else:
            assert page["inventory_revision"] == revision
            assert page["snapshot_revision"] != first_snapshot
        ids = [row["account_id"] for row in page["rows"]]
        assert ids == sorted(ids) and ids[0] > cursor
        assert page["next_after_account_id"] in (None, ids[-1])
        collected.extend(ids)
        cursor = page["next_after_account_id"]
        if cursor is not None:
            account = cursor if pages % 2 == 0 else cursor + 1
            identifier = rows[account - 1][store.ID_FIELD]
            previous = _query(backend, account)["row"]
            _update(backend, identifier, quota_remaining=previous["quota_remaining"] - 1,
                    usage_revision=previous["usage_revision"] + 1)
            current = _query(backend, account)["row"]
            assert current["row_revision"] > previous["row_revision"]
            assert current["usage_revision"] > previous["usage_revision"]
    assert collected == list(range(1, size + 1))
    assert pages == (size + 24) // 25
    print(f"{'SQLite' if backend else 'JSON'} · {size} accounts · {pages} HTTP pages · {time.monotonic() - started:.2f}s")


def test_same_count_identity_aba_and_account_id_reuse(backend):
    row = _ready_row(1, time.time())
    _insert(backend, [row])
    first = _query(backend, 1)
    identifier = row[store.ID_FIELD]
    _update(backend, identifier, workspace_id="workspace-changed")
    second = _query(backend, 1)
    _update(backend, identifier, workspace_id=row[M]["workspace_id"])
    third = _query(backend, 1)
    assert _epoch(first)[0] == _epoch(second)[0] == _epoch(third)[0]
    assert _epoch(first)[1] + 2 == _epoch(second)[1] + 1 == _epoch(third)[1]
    assert first["row"]["row_revision"] < second["row"]["row_revision"] < third["row"]["row_revision"]
    assert first["row"]["usage_revision"] == second["row"]["usage_revision"] == third["row"]["usage_revision"]
    if backend is None:
        _save_json([])
    else:
        with backend._transaction(write=True) as db:
            db.execute("DELETE FROM accounts WHERE id = ?", (identifier,))
    assert _query(backend, 1)["row"] is None
    row[M]["usage_revision"] = third["row"]["usage_revision"] + 1
    _insert(backend, [row])
    rebuilt = _query(backend, 1)
    assert _epoch(third)[1] + 2 == _epoch(rebuilt)[1]
    assert rebuilt["row"]["usage_revision"] > third["row"]["usage_revision"]
    assert rebuilt["row"]["row_revision"] > third["row"]["row_revision"]


def test_point_write_replay_and_stale_epoch_guard(backend):
    if backend is None:
        store.rotate_inventory_epoch()
        receive = managed.receive
    else:
        receive = lambda *args, **options: sqlite_receive(backend, *args, **options)
    initial = _query(backend, 1)
    assert initial["row"] is None
    body = command(state="paused", reason="operator_pause")
    with pytest.raises(managed.ProtocolError, match="inventory_epoch_changed"):
        receive(SOURCE, 1, {**body, "expected_inventory_epoch": "0" * 32}, DIGEST, envelope=True)
    assert without_as_of(_query(backend, 1)) == without_as_of(initial)
    status, result = receive(SOURCE, 1, {**body, "expected_inventory_epoch": _epoch(initial)[0]}, DIGEST, envelope=True)
    assert status == 202
    status, replay = receive(SOURCE, 1, body, DIGEST, envelope=True)
    assert status == 200
    reopen = SqliteLedger.open_readonly(backend.path.parent, backend.identity) if backend else None
    assert without_as_of(result) == without_as_of(replay) == without_as_of(_query(reopen, 1))


def test_cross_account_shared_alias_changes_rows_but_not_inventory(backend, monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr(managed.time, "time", lambda: now)
    row = _ready_row(1, now)
    legacy = {store.ID_FIELD: "shared-legacy", "user_id": row[M]["web_user_id"]}
    if backend is None:
        _insert(backend, [row, legacy])
    else:
        backend.insert_account(row)
        backend.insert_account(legacy)
    before = _query(backend, 1)
    if backend is None:
        legacy[L] = {"id": "lease", "expires": now + 5}
        _save_json([row, legacy])
    else:
        lease = backend.reserve_identity(legacy[store.ID_FIELD])
        assert lease
    blocked = _query(backend, 1)
    assert blocked["inventory_revision"] == before["inventory_revision"]
    assert blocked["row"]["row_revision"] > before["row"]["row_revision"]
    assert blocked["row"]["usage_revision"] == before["row"]["usage_revision"]
    assert blocked["row"]["dispatch_block_reason"] == "generation_lease"
    if backend is None:
        now += 5
        expired = _query(backend, 1)
        assert expired["as_of"] != blocked["as_of"]
        assert expired["row"]["row_revision"] == blocked["row"]["row_revision"]
        assert "dispatch_block_reason" not in expired["row"]
        legacy.pop(L)
        _save_json([row, legacy])
    else:
        assert backend.release_reservation(legacy[store.ID_FIELD], lease)
    released = _query(backend, 1)
    assert released["row"]["row_revision"] > blocked["row"]["row_revision"]
    assert "dispatch_block_reason" not in released["row"]


def test_restore_rotates_epoch_and_refuses_corrupt_version(backend, tmp_path):
    _insert(backend, [_ready_row(1, time.time())])
    initial = _query(backend, 1)
    if backend is None:
        backup = store._path().read_bytes()
        damaged = json.loads(backup)
        damaged.pop(FIELD)
        store._path().write_text(json.dumps(damaged))
        with pytest.raises(store.StoreUnavailable, match="inventory"):
            _query(backend, 1)
        store._path().write_bytes(backup)
        store.rotate_inventory_epoch()
        restored = None
    else:
        backup = backup_ledger(backend, tmp_path / "retained")
        with backend._transaction(write=True) as db:
            db.execute("DELETE FROM inventory_epoch")
        with pytest.raises(LedgerUnavailable, match="inventory"):
            _query(backend, 1)
        target = tmp_path / "restored"
        identity = prepare_sqlite_copy(backup.path.parent, target, expected_identity=backup.identity)
        assert identity != backup.identity
        restored = SqliteLedger.open_readonly(target, identity)
    applied = _query(restored, 1)
    assert _epoch(applied)[0] != _epoch(initial)[0]
    assert applied["row"]["account_id"] == initial["row"]["account_id"]


def test_existing_sqlite_v11_backup_upgrades_in_new_directory(tmp_path):
    directory = tmp_path / "v11"
    directory.mkdir()
    source = directory / "accounts.sqlite3"
    identity = LedgerIdentity(uuid4().hex, "inventory-test", 11)
    row = _ready_row(1, time.time())
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA.removesuffix(INVENTORY_SCHEMA))
        db.execute("PRAGMA user_version=11")
        db.execute("INSERT INTO ledger VALUES (1, ?, ?)", (identity.ledger_id, identity.batch_id))
        db.execute("INSERT INTO accounts(payload) VALUES (?)", (json.dumps(row),))
    target = tmp_path / "upgraded"
    upgraded = prepare_sqlite_copy(directory, target, expected_identity=identity)
    assert upgraded.version == SCHEMA_VERSION
    assert upgraded.ledger_id != identity.ledger_id
    assert upgraded.batch_id == identity.batch_id
    ledger = SqliteLedger.open_readonly(target, upgraded)
    assert ledger.get_account(row[store.ID_FIELD]) == row
    assert _query(ledger, 1)["row"]["row_revision"] == 1
    with closing(sqlite3.connect(source)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (11,)



def test_persisted_uncertainty_is_part_of_versioned_quota(backend):
    row = _ready_row(1, time.time())
    _insert(backend, [row])
    first = _query(backend, 1)
    _update(backend, row[store.ID_FIELD], usage_balance_uncertain=True,
            usage_revision=first["row"]["usage_revision"] + 1)
    uncertain = _query(backend, 1)
    assert uncertain["inventory_revision"] == first["inventory_revision"]
    assert uncertain["row"]["row_revision"] > first["row"]["row_revision"]
    assert uncertain["row"]["usage_revision"] > first["row"]["usage_revision"]
    assert uncertain["row"]["quota_uncertain"] is True
    assert uncertain["row"]["quota_remaining"] is None
    assert uncertain["row"]["state"] == "quota_wait"



def test_inventory_and_receipts_use_same_view_during_write(backend, monkeypatch):
    row = _ready_row(1, time.time())
    _insert(backend, [row])
    initial = _query(backend)

    def inject_write():
        with monkeypatch.context() as nested:
            if backend is None:
                nested.setattr(store, "_read_snapshot", original)
            else:
                nested.setattr(http_sqlite_readonly, "_held_alias_reasons", original)
            _update(backend, row[store.ID_FIELD], workspace_id="changed", quota_remaining=4)
            _insert(backend, [_ready_row(2, time.time())])

    if backend is None:
        original = store._read_snapshot

        def read_then_mutate(*args, **kwargs):
            snapshot = original(*args, **kwargs)
            inject_write()
            return snapshot

        with monkeypatch.context() as during:
            during.setattr(store, "_read_snapshot", read_then_mutate)
            previous = _query(backend)
    else:
        original = http_sqlite_readonly._held_alias_reasons

        def read_aliases_after_mutation(db, identifiers):
            inject_write()
            return original(db, identifiers)

        with monkeypatch.context() as during:
            during.setattr(http_sqlite_readonly, "_held_alias_reasons", read_aliases_after_mutation)
            previous = _query(backend)

    assert without_as_of(previous) == without_as_of(initial)
    new = _query(backend)
    assert len(new["rows"]) == 2
    assert new["rows"][0]["workspace_id"] == "changed"
    assert new["rows"][0]["quota_remaining"] == 4
    assert new["inventory_revision"] != initial["inventory_revision"]
