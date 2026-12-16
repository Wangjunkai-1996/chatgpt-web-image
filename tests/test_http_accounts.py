"""Canonical storage checks, including actual concurrent worker processes."""
import fcntl
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from cgimg.auth import reset_at, store, tokens
from cgimg import http_accounts as accounts, http_managed as managed
from cgimg import http_account_lock_timing as lock_timing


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


@pytest.mark.parametrize("wait_ms,hold_ms", [(10, 20), (10, 65), (65, 10)])
def test_slow_account_lock_logs_only_timings_after_unlock(auth_path, monkeypatch, wait_ms, hold_ms):
    seed()
    ticks = iter((0, wait_ms * 1_000_000, (wait_ms + hold_ms) * 1_000_000))
    monkeypatch.setattr(accounts, "time", SimpleNamespace(monotonic_ns=lambda: next(ticks), time=lambda: 100.125))
    records = []

    def log_timing(_format, line):
        with auth_path.with_suffix(".lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            records.append(json.loads(line))

    monkeypatch.setattr(lock_timing._log, "info", log_timing)
    with accounts._locked(operation="receive_managed_account"):
        assert len(accounts._read_all()) == 2
    expected = [{"event": "image_account_lock_timing", "operation": "receive_managed_account",
                 "wait_ms": wait_ms, "hold_ms": hold_ms,
                 "lock_acquired_at": "1970-01-01T00:01:40.060+00:00" if hold_ms == 65
                 else "1970-01-01T00:01:40.115+00:00", "lock_released_at": "1970-01-01T00:01:40.125+00:00"}]
    assert records == (expected if max(wait_ms, hold_ms) >= 50 else [])


def test_slow_lock_log_failure_preserves_store_error(auth_path, monkeypatch):
    auth_path.write_text("invalid JSON")
    monkeypatch.setattr(accounts, "_LOCK_TIMING_LOG_THRESHOLD_MS", 0)

    def broken_log(*args):
        raise OSError("synthetic log failure")

    monkeypatch.setattr(lock_timing._log, "info", broken_log)
    with pytest.raises(accounts.StoreUnavailable), accounts._locked(operation="receive_managed_account"):
        accounts._read_all()


def test_management_snapshot_reads_legacy_file_without_migrating(auth_path):
    legacy = '{"access_token":"synthetic-token"}'
    auth_path.write_text(legacy)
    with pytest.raises(accounts.StoreUnavailable, match="inventory"):
        managed.query("test-source", 42)
    assert auth_path.read_text() == legacy
    assert not auth_path.with_suffix(".lock").exists()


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
