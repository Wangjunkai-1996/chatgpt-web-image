"""Canonical storage checks, including actual concurrent worker processes."""
import json
import subprocess
import sys

import pytest

from cgimg.auth import reset_at, store, tokens
from cgimg import http_accounts as accounts


@pytest.fixture
def auth_path(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    # bind_account assigns these directly; let pytest restore their original values.
    monkeypatch.setattr(store, "load_accounts", store.load_accounts)
    monkeypatch.setattr(store, "save_accounts", store.save_accounts)
    path = tmp_path / "cgimg/auth.json"
    path.parent.mkdir()
    return path


def seed():
    rows = [{accounts.ID_FIELD: name, "user_id": name, "access_token": name,
             "refresh_token": "refresh-" + name, "id_token": "id-" + name}
            for name in ("first", "second")]
    accounts._save_all(rows)
    return rows


def read(path):
    return json.loads(path.read_text())["accounts"]


def test_ids_are_durable_unique_and_preserve_other_rows(auth_path):
    accounts._save_all([{"access_token": "a", accounts.ID_FIELD: "duplicate"},
                        {"access_token": "b", accounts.ID_FIELD: "duplicate"},
                        {"access_token": "c"}, {"note": "no token"}])
    first = accounts.load_dispatch_accounts()
    assert len({row[accounts.ID_FIELD] for row in first}) == 3
    assert first == accounts.load_dispatch_accounts()
    assert read(auth_path)[-1] == {"note": "no token"}


def test_worker_can_rotate_all_credentials_twice(auth_path):
    original = seed()
    accounts.bind_account("first")
    for sequence in (1, 2):
        row = store.load_accounts()[0]
        for key in ("access_token", "refresh_token", "id_token"):
            row[key] = key + str(sequence)
        store.save_accounts([row])
        assert store.load_accounts()[0] == row
    assert read(auth_path)[1] == original[1]
    assert auth_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("field", ["access_token", "refresh_token", "id_token"])
def test_external_credential_change_is_not_overwritten(auth_path, field):
    seed()
    accounts.bind_account("first")
    worker_row = store.load_accounts()[0]
    external = read(auth_path)
    external[0][field] = "external-change"
    accounts._save_all(external)
    with pytest.raises(RuntimeError, match="credentials changed"):
        store.save_accounts([worker_row])
    with pytest.raises(RuntimeError, match="credentials changed"):
        store.load_accounts()
    assert read(auth_path) == external


def test_deleted_account_cannot_be_resurrected(auth_path):
    original = seed()
    accounts.bind_account("first")
    row = store.load_accounts()[0]
    accounts._save_all([original[1]])
    with pytest.raises(RuntimeError, match="removed"):
        store.save_accounts([row])
    assert read(auth_path) == [original[1]]


@pytest.mark.parametrize("backfill", [False, True])
def test_native_refresh_upsert_keeps_single_reserved_record(auth_path, monkeypatch, backfill):
    original = seed()
    original[0]["user_id"] = ""
    accounts._save_all(original)
    accounts.bind_account("first")
    row = store.load_accounts()[0]
    if backfill:
        row["user_id"] = "newly-discovered-user"
    monkeypatch.setattr(tokens, "_refresh_request", lambda token: {
        "access_token": "new-access", "refresh_token": "new-refresh", "id_token": "new-id"})
    assert tokens.refresh_for(row, force=True) == "new-access"
    persisted = read(auth_path)
    assert len(persisted) == 2 and persisted[1] == original[1]
    assert persisted[0]["refresh_token"] == "new-refresh"
    assert store.load_accounts()[0]["id_token"] == "new-id"


def test_foreign_or_ambiguous_worker_updates_are_rejected(auth_path):
    original = seed()
    accounts.bind_account("first")
    with pytest.raises(RuntimeError, match="only update"):
        store.save_accounts(original)
    assert read(auth_path) == original
    original[1][accounts.ID_FIELD] = "first"
    accounts._save_all(original)
    with pytest.raises(RuntimeError, match="ambiguous"):
        store.load_accounts()


def test_cooldown_is_targeted_and_never_shortened(auth_path, monkeypatch):
    original = seed()
    now = 1_800_000_000
    monkeypatch.setattr(accounts.time, "time", lambda: now)
    accounts.cooldown_account("first")
    current = read(auth_path)
    assert reset_at.to_epoch(current[0]["restore_at"], now) == now + 900
    assert current[1] == original[1]
    current[0]["restore_at"] = reset_at.to_iso(now + 10 * 86400)
    accounts._save_all(current)
    accounts.cooldown_account("first", seconds=60)
    assert read(auth_path) == current


def test_legacy_migration_then_binding_has_no_recursive_lock(auth_path):
    auth_path.write_text(json.dumps({"access_token": "legacy", "refresh_token": "refresh"}))
    code = """
from cgimg.http_accounts import bind_account, load_dispatch_accounts
from cgimg.auth import store
row = load_dispatch_accounts()[0]
bind_account(row['_cgimg_http_id'])
row = store.load_accounts()[0]
row['last_quota'] = 3
store.save_accounts([row])
"""
    subprocess.run([sys.executable, "-c", code], check=True, timeout=5)
    assert json.loads(auth_path.read_text())["version"] == 2
    assert read(auth_path)[0]["last_quota"] == 3


def test_two_processes_preserve_both_account_updates(auth_path):
    seed()
    code = """
import pathlib, sys, time
from cgimg.http_accounts import bind_account
from cgimg.auth import store
identity, barrier = sys.argv[1], pathlib.Path(sys.argv[2])
bind_account(identity)
(barrier / identity).touch()
deadline = time.monotonic() + 5
while not all((barrier / name).exists() for name in ('first', 'second')):
    assert time.monotonic() < deadline
    time.sleep(.01)
for sequence in range(20):
    row = store.load_accounts()[0]
    for key in ('access_token', 'refresh_token', 'id_token'):
        row[key] = identity + key + str(sequence)
    row['last_quota'] = sequence
    store.save_accounts([row])
"""
    children = [subprocess.Popen([sys.executable, "-c", code, name, str(auth_path.parent)],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for name in ("first", "second")]
    try:
        for child in children:
            _, stderr = child.communicate(timeout=10)
            assert child.returncode == 0, stderr
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()
    current = read(auth_path)
    assert len(current) == 2
    for row in current:
        assert row["last_quota"] == 19
        assert row["access_token"] == row[accounts.ID_FIELD] + "access_token19"
