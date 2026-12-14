"""Account pool observations include fast operations and failed attempts."""
from collections import Counter
from contextlib import closing
import errno
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

from cgimg import http_account_lock_timing as timing, http_accounts as accounts, http_dispatch, http_leases
from cgimg import http_sqlite_ledger as sqlite_ledger


@pytest.fixture
def observations(tmp_path, monkeypatch):
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path))
    monkeypatch.setattr(timing, "_histogram", Counter())
    monkeypatch.delenv(timing.DIAGNOSTIC_FD_ENV, raising=False)
    return tmp_path


def counts():
    return {(row["operation"], row["phase"], row["outcome"]): row["count"]
            for row in timing.pool_timing_snapshot()["series"]}


def test_fast_selection_readiness_and_disk_write_outcomes(observations, monkeypatch):
    accounts._save_all([{"access_token": "synthetic-token-for-this-test"}])
    assert accounts.read_dispatch_pool().configured == 1
    pool = accounts.load_dispatch_pool()
    assert pool.configured == 1

    def fail_sync(_):
        raise OSError(errno.EIO, "private diagnostic detail")

    monkeypatch.setattr(accounts.os, "fsync", fail_sync)
    with pytest.raises(OSError, match="private diagnostic detail"):
        http_leases.claim_account(pool.candidates[0][accounts.ID_FIELD], 5)

    assert counts() == {
        ("claim_legacy_account", "lock_wait", "ok"): 1,
        ("claim_legacy_account", "lock_hold", "ok"): 1,
        ("claim_legacy_account", "total", "error"): 1,
        ("select_pool", "lock_wait", "ok"): 1,
        ("select_pool", "lock_hold", "ok"): 1,
        ("select_pool", "total", "ok"): 1,
        ("ready_pool", "total", "ok"): 1,
        ("json_save", "total", "ok"): 2,
        ("json_save", "total", "error"): 1,
    }
    exposed = json.dumps(timing.pool_timing_snapshot())
    assert "synthetic-token-for-this-test" not in exposed
    assert "private diagnostic detail" not in exposed
    assert str(observations) not in exposed


@pytest.mark.parametrize(("failure", "error", "outcome"), [
    (BlockingIOError(errno.EAGAIN, "held"), accounts.PoolLockBusy, "busy"),
    (OSError(errno.EIO, "failed"), OSError, "error"),
])
def test_nonblocking_lock_outcomes(observations, monkeypatch, failure, error, outcome):
    def fail_lock(*_):
        raise failure

    monkeypatch.setattr(accounts.fcntl, "flock", fail_lock)
    with pytest.raises(error):
        accounts.load_dispatch_pool(blocking=False)
    assert counts() == {
        ("select_pool", "lock_wait", outcome): 1,
        ("select_pool", "total", outcome): 1,
    }


def test_dispatch_observes_initial_and_continued_reservations(observations):
    dispatcher = http_dispatch.Dispatcher(load_accounts=lambda: [
        {accounts.ID_FIELD: "synthetic-account-id", "access_token": "synthetic-token"},
    ])
    payload = SimpleNamespace(_deadline=time.monotonic() + 5)
    try:
        for continuation in (False, True):
            reservation, = dispatcher._reserve_with_wait(1, set(), payload, {}, "wait_ms", continuation=continuation)
            dispatcher._release(reservation)
    finally:
        dispatcher.close()
    assert counts() == {
        (operation, phase, "ok"): 1
        for operation in ("reserve_initial", "reserve_continuation")
        for phase in ("mutex_wait", "total")
    }


def test_buckets_keep_fast_samples_and_drop_unknown_labels(observations):
    overflow = timing.pool_timing_snapshot()["upper_bounds_ms"][-1] + 1
    for duration in (0.1, 1, 1.1, 50, overflow):
        timing.record_pool_timing("select_pool", "total", duration)
    timing.record_pool_timing("unknown-private-label", "total", 10)
    snapshot = timing.pool_timing_snapshot()
    row, = snapshot["series"]
    assert row["count"] == 5
    assert row["buckets"] == [
        2 if bound == 1 else 1 if bound in (2, 50) else 0
        for bound in snapshot["upper_bounds_ms"]
    ] + [1]


def test_sqlite_transaction_timings_distinguish_busy_begin_and_local_writer(observations, monkeypatch):
    ledger = sqlite_ledger.initialize_isolated(observations / "ledger", "timing")
    monkeypatch.setattr(sqlite_ledger, "_SQLITE_WAIT_SECONDS", 0)
    with closing(sqlite3.connect(ledger.path, isolation_level=None, timeout=0)) as rival:
        rival.execute("BEGIN IMMEDIATE")
        # WAL is already open and this other connection holds the writer slot.
        with pytest.raises(sqlite_ledger.LedgerBusy, match="ledger contention"):
            with ledger._transaction(write=True):
                pytest.fail("Busy BEGIN exposed a writer")
        rival.rollback()
    with ledger._transaction(write=True):
        with pytest.raises(sqlite_ledger.LedgerBusy, match="local writer contention"):
            with ledger._transaction(write=True):
                pytest.fail("Busy local writer lock exposed a writer")
    series = counts()
    assert series["sqlite_write_transaction", "begin", "busy"] == 1
    assert series["sqlite_ledger", "mutex_wait", "busy"] == 1
    for phase in ("connect", "begin", "verify", "transaction_body", "commit"):
        assert series["sqlite_read_transaction", phase, "ok"] == 1
        assert series["sqlite_write_transaction", phase, "ok"] >= 1


def test_legacy_child_run_and_settlement_error_are_observed(observations, monkeypatch):
    monkeypatch.setattr(http_dispatch, "claim_account", lambda *_args, **_kwargs: "lease")
    monkeypatch.setattr(http_dispatch.subprocess, "run", lambda *_args, **_kwargs:
                        SimpleNamespace(stdout='{"data":[{"b64_json":"image"}]}', returncode=0))

    def fail_settlement(*_):
        raise OSError("synthetic settlement failure")

    monkeypatch.setattr(http_dispatch, "release_account", fail_settlement)
    monkeypatch.setattr(http_dispatch, "record_settlement_failure", lambda: None)
    payload = SimpleNamespace(_deadline=time.monotonic() + 5, model_dump_json=lambda **_: "{}")
    with pytest.raises(OSError, match="synthetic settlement failure"):
        http_dispatch._run_legacy("account", payload, None, SimpleNamespace(), {})
    assert counts() == {
        ("legacy_worker", "total", "ok"): 1,
        ("legacy_worker", "settlement", "error"): 1,
    }
