"""Offline recovery, drain, alert and ownership checks."""
from contextlib import closing
import json
import pickle
import sqlite3
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from cgimg import http_operations, http_sqlite_ledger, http_worker_cleanup
from cgimg.http_accounts import ID_FIELD
from cgimg.http_api import create_app
from cgimg.http_event_log import image_event_log
from cgimg.http_managed_schema import M
from cgimg.http_operations import Operations
from cgimg.http_release_control import ReleaseControl
from cgimg.http_sqlite_generation import (
    claim_generation, generation_status, pending_generations, record_generation_debit,
    record_generation_rejection, record_submit_intent,
)
from cgimg.http_sqlite_refresh import reserve_refresh
from cgimg.http_worker_cleanup import record_settlement_failure
from tests.test_http_api import KEY
from tests.test_http_release_control import release_env
from tests.test_http_sqlite_release_control import sqlite_release
from tests.test_http_sqlite_terminal import _upstream_quota_issue
from tests.test_http_sqlite_usage import _claim, scenario


def test_confirmed_debit_recovers_once_after_contention(scenario, tmp_path, caplog, monkeypatch):
    ledger, row, now = scenario
    attempt = _claim(ledger, row, now - 8)
    assert record_submit_intent(ledger, attempt, clock=lambda: now - 6)
    assert record_generation_debit(ledger, attempt, clock=lambda: now - 5)
    monkeypatch.setattr(http_sqlite_ledger, "_SETTLEMENT_WAIT_SECONDS", 0)
    directory = tmp_path / "events"
    monitor = Operations(ledger, directory)
    with image_event_log(str(directory)), caplog.at_level("INFO", logger="uvicorn.error"):
        record_settlement_failure((ledger, attempt))
        assert ledger.settlements.counts() == (1, 1)
        with pytest.raises(TypeError, match="original process"):
            pickle.dumps(ledger)
        with closing(sqlite3.connect(ledger.path)) as db:
            db.execute("BEGIN IMMEDIATE")
            monitor.tick()
            monitor.tick()
            assert pending_generations(ledger) == [attempt]
            assert ledger.settlements.counts() == (1, 1)
        monitor.tick()
        assert ledger.settlements.counts() == (0, 1)
        status = generation_status(ledger, attempt)
        assert status.outcome == "used" and status.delivered is False
        assert status.failure_code == "worker_interrupted"
        assert not pending_generations(ledger)
        state = ledger.get_account(attempt.account_id)[M]
        assert (state["usage_revision"], state["quota_remaining"], state["successful_images_total"]) == (92, 2, 70)
        monitor.tick()
        assert ledger.get_account(attempt.account_id)[M] == state
    captured = [json.loads(r.message) for r in caplog.records if r.name == "uvicorn.error"]
    assert [r["settlement_failures"] for r in captured if r["event"] == "image_settlement_alert"] == [1, 0]
    assert sum(r["event"] == "image_daily_report" for r in captured) == 1
    assert attempt.attempt_id not in caplog.text
    records = [json.loads(line) for line in (directory / "events.jsonl").read_text().splitlines()]
    assert [r["event"] for r in records] == ["image_worker_settlement_failed", "image_worker_settlement_recovered"]
    assert all(r["attempt_id"] == attempt.attempt_id for r in records)
    assert "synthetic" not in repr(records) + caplog.text


@pytest.mark.parametrize("kind", ["conflict", "refresh", "unknown", "unregistered", "rejected"])
def test_online_recovery_requires_owner_and_unambiguous_evidence(scenario, kind, caplog):
    ledger, row, now = scenario
    attempt = _claim(ledger, row, now - 10)
    if kind == "refresh":
        assert reserve_refresh(ledger, attempt, expected_access_token=row["access_token"], clock=lambda: now - 6)
    else:
        assert record_submit_intent(ledger, attempt, clock=lambda: now - 6)
        if kind in ("conflict", "rejected"):
            assert record_generation_rejection(ledger, attempt, _upstream_quota_issue(),
                                               rejected_submit=True, clock=lambda: now - 5)
        if kind in ("conflict", "unregistered"):
            assert record_generation_debit(ledger, attempt, clock=lambda: now - 4) == (kind == "unregistered")
    if kind != "unregistered":
        record_settlement_failure((ledger, attempt))
    before = ledger.get_account(attempt.account_id)
    Operations(ledger, None).tick()
    if kind == "rejected":
        assert generation_status(ledger, attempt).outcome == "rejected"
        assert ledger.settlements.counts() == (0, 1)
        return
    assert pending_generations(ledger) == [attempt]
    assert ledger.get_account(attempt.account_id) == before
    assert ledger.settlements.counts() == ((0, 0) if kind == "unregistered" else (1, 1))
    if kind == "conflict":
        assert '"evidence_conflicts": 1' in caplog.text


def test_drain_keeps_pending_until_original_admission_settles(sqlite_release, monkeypatch):
    ledger, _, _ = sqlite_release
    gate = ledger._write_gate
    monkeypatch.setattr(http_worker_cleanup, "_settlement_failures", 0)
    control = ReleaseControl(gate, SimpleNamespace(activity=dict), sqlite_ledger=ledger)
    with gate.instance(require_existing=True):
        with gate.enter() as admitted:
            assert admitted
            attempt = claim_generation(ledger, "fixture", time.time() + 60)
            record_settlement_failure((ledger, attempt))
        assert not control.execute(["drain"])["drain_complete"]
        assert control.execute(["status"])["settlement_failures"] == 1
        Operations(ledger, None).tick()
        status = control.execute(["status"])
        assert status["settlement_failures_total"] == 1 and status["settlement_failures"] == 0
        assert status["drain_complete"] and generation_status(ledger, attempt).outcome == "not_sent"
        record_settlement_failure()
        assert not control.execute(["status"])["drain_complete"]


def test_lifespan_runs_recovery_without_event_directory(sqlite_release, monkeypatch):
    ledger, _, _ = sqlite_release
    monkeypatch.setattr(http_operations, "_INTERVAL", .01)
    with TestClient(create_app(KEY, sqlite_writer=ledger, maintenance_enabled=False)):
        with ledger._write_gate.enter() as admitted:
            assert admitted
            attempt = claim_generation(ledger, "fixture", time.time() + 30)
            record_settlement_failure((ledger, attempt))
        deadline = time.monotonic() + 2
        while ledger.settlements.counts()[0] and time.monotonic() < deadline:
            time.sleep(.01)
        assert ledger.settlements.counts() == (0, 1)
        assert generation_status(ledger, attempt).outcome == "not_sent"


def test_six_confirmed_failures_leave_expired_refresh_untouched(scenario, caplog):
    ledger, row, now = scenario
    refresh = _claim(ledger, row, now - 150)
    assert reserve_refresh(ledger, refresh, expected_access_token=row["access_token"], clock=lambda: now - 145)
    attempts = []
    for i in range(6):
        identifier = f"synthetic-{i}"
        ledger.insert_account({ID_FIELD: identifier, "access_token": f"fixture-{i}"})
        attempt = claim_generation(ledger, identifier, now - 10, clock=lambda: now - 20)
        assert record_submit_intent(ledger, attempt, clock=lambda: now - 19)
        assert record_generation_debit(ledger, attempt, clock=lambda: now - 18)
        record_settlement_failure((ledger, attempt))
        attempts.append(attempt)
    monitor = Operations(ledger, None)
    monitor.tick()
    assert ledger.settlements.counts() == (2, 6)
    monitor.tick()
    assert ledger.settlements.counts() == (0, 6)
    assert pending_generations(ledger) == [refresh]
    assert generation_status(ledger, refresh).refresh_pending
    assert '"expired_generation_reservations": 1' in caplog.text
    for attempt in attempts:
        status = generation_status(ledger, attempt)
        assert status.outcome == "used" and status.delivered is False
