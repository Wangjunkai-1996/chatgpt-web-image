"""Retain startup work until the inherited release lock proves worker exit."""
import json
import subprocess
import sys
import time

import pytest

from cgimg.http_accounts import ID_FIELD
from cgimg.http_event_log import image_event_log
from cgimg.http_managed_schema import M, receipt
from cgimg.http_release import ReleaseGate
from cgimg.http_sqlite_generation import (
    block_generation_submission, claim_generation, generation_status, pending_generations, record_managed_debit,
    record_managed_rejection, record_submit_intent,
)
from cgimg.http_sqlite_ledger import SqliteLedger
from cgimg.http_sqlite_maintenance import claim_quota_recheck
from cgimg.http_sqlite_recovery import RecoverySummary, recover_sqlite_instance
from tests.test_http_sqlite_permit import _replace, stores
from tests.test_http_sqlite_terminal import _upstream_quota_issue
from tests.test_http_sqlite_usage import _claim, scenario


def test_restart_releases_orphaned_read_only_maintenance(scenario, tmp_path):
    isolated, row, now = scenario
    isolated.insert_account(row)
    work = claim_quota_recheck(isolated, clock=lambda: now + 7200)
    assert work is not None
    permit = tmp_path / "maintenance-release" / "state"
    permit.parent.mkdir(mode=0o700)
    gate = ReleaseGate(permit, isolated.path, sqlite_identity=isolated.identity)
    gate.lock_path.touch(mode=0o600)
    with gate.instance():
        pass
    _replace(permit, gate._target, "running")
    ledger = SqliteLedger.open_guarded(isolated.path.parent, isolated.identity, permit)
    account_before = ledger.get_account(work.account_id)
    with recover_sqlite_instance(ledger) as summary:
        assert summary.maintenance_released == 1
        assert ledger.get_account(work.account_id) == account_before
        with ledger._transaction() as db:
            assert db.execute("SELECT count(*) FROM held_aliases").fetchone() == (0,)
    with recover_sqlite_instance(ledger) as summary:
        assert summary.maintenance_released == 0


def test_recovery_waits_for_orphaned_worker_to_exit(stores, tmp_path):
    permit, _, ledger, gate, target = stores
    _replace(permit, target, "running")
    ledger.insert_account({ID_FIELD: "unsent", "access_token": "synthetic"})
    attempt = claim_generation(ledger, "unsent", 200, clock=lambda: 100)
    with pytest.raises(FileNotFoundError), recover_sqlite_instance(ledger):
        pass
    assert pending_generations(ledger) == [attempt]
    with gate.instance():
        pass

    ready, stop = tmp_path / "worker-ready", tmp_path / "worker-stop"
    worker = """
from pathlib import Path
import sys
import time
from cgimg.http_release import ReleaseGate
from cgimg.http_sqlite_ledger import LedgerIdentity

permit, database, ledger_id, batch_id, ready, stop = sys.argv[1:]
gate = ReleaseGate(permit, database, sqlite_identity=LedgerIdentity(ledger_id, batch_id))
assert gate.worker_admitted()
Path(ready).touch()
deadline = time.monotonic() + 5
while not Path(stop).exists() and time.monotonic() < deadline:
    time.sleep(0.01)
"""
    owner = """
import os
import subprocess
import sys
from cgimg.http_release import ReleaseGate, worker_options
from cgimg.http_sqlite_ledger import LedgerIdentity

worker, permit, database, ledger_id, batch_id, ready, stop = sys.argv[1:]
gate = ReleaseGate(permit, database, sqlite_identity=LedgerIdentity(ledger_id, batch_id))
with gate.instance(require_existing=True), gate.enter() as admitted:
    assert admitted
    subprocess.Popen([sys.executable, '-c', worker, *sys.argv[2:]], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **worker_options({}))
    os._exit(0)
"""
    result = subprocess.run([sys.executable, "-c", owner, worker, str(permit), str(ledger.path),
                             ledger.identity.ledger_id, ledger.identity.batch_id, str(ready), str(stop)],
                            capture_output=True, text=True, timeout=5, check=False)
    assert result.returncode == 0, result.stderr
    try:
        deadline = time.monotonic() + 3
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()
        with pytest.raises(BlockingIOError), recover_sqlite_instance(ledger):
            pass
        assert pending_generations(ledger) == [attempt]
    finally:
        stop.touch()
    deadline = time.monotonic() + 3
    while True:
        try:
            with recover_sqlite_instance(ledger, clock=lambda: 210) as summary:
                assert summary == RecoverySummary(not_sent=1, rejected=0, used=0, pending=0)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)
    assert generation_status(ledger, attempt).outcome == "not_sent"
    assert not record_submit_intent(ledger, attempt, clock=lambda: 110)


@pytest.mark.parametrize("evidence, blocked, outcome, failure", [
    ("unknown", False, None, None),
    ("unknown", True, None, None),
    ("rejected", False, "rejected", None),
    ("used", False, "used", "worker_interrupted"),
    ("used", True, "used", "lease_revoked"),
    ("conflicted", False, None, None),
])
def test_restart_releases_only_a_verified_terminal_attempt(scenario, tmp_path, evidence, blocked, outcome, failure):
    isolated, row, now = scenario
    attempt = _claim(isolated, row, now)
    assert record_submit_intent(isolated, attempt, clock=lambda: now + 2)
    if evidence in {"rejected", "conflicted"}:
        assert record_managed_rejection(isolated, attempt, _upstream_quota_issue(), rejected_submit=True,
                                        clock=lambda: now + 3)
    if evidence in {"used", "conflicted"}:
        assert record_managed_debit(isolated, attempt, clock=lambda: now + 4) == (evidence == "used")
    if blocked:
        assert block_generation_submission(isolated, attempt)
    permit = tmp_path / "release" / "state"
    permit.parent.mkdir(mode=0o700)
    gate = ReleaseGate(permit, isolated.path, sqlite_identity=isolated.identity)
    gate.lock_path.touch(mode=0o600)
    with gate.instance():
        pass
    _replace(permit, gate._target, "running")
    ledger = SqliteLedger.open_guarded(isolated.path.parent, isolated.identity, permit)
    still_pending = outcome is None
    log_dir = tmp_path / "events"
    with image_event_log(str(log_dir)), recover_sqlite_instance(ledger, clock=lambda: now + 121) as summary:
        assert summary == RecoverySummary(not_sent=0, rejected=int(outcome == "rejected"),
                                          used=int(outcome == "used"), pending=int(still_pending))
        assert pending_generations(ledger) == ([attempt] if still_pending else [])
        status = generation_status(ledger, attempt)
        assert (status.outcome, status.delivered, status.failure_code) == (
            outcome, None if still_pending else False, failure)
    if still_pending:
        event = json.loads((log_dir / "events.jsonl").read_text())
        assert event.pop("at")
        reason = "evidence_conflict" if evidence == "conflicted" else "submission_outcome_unknown"
        assert event == {"event": "image_attempt_recovery_hold", "attempt_id": attempt.attempt_id,
                         "hold_reason": reason}
    else:
        assert not (log_dir / "events.jsonl").read_text()
    with recover_sqlite_instance(ledger, clock=lambda: now + 122) as summary:
        assert summary == RecoverySummary(not_sent=0, rejected=0, used=0, pending=int(still_pending))
    if outcome == "used":
        state = receipt(ledger.get_account(attempt.account_id)[M])
        assert (state["quota_remaining"], state["successful_images_total"], state["usage_revision"]) == (2, 70, 92)
        (event,) = state["recent_usage"]
        assert (event["outcome"], event["charge"], event["code"]) == ("failure", "used", failure)
        assert "slot" not in event  # Recovery completed after the original quota cycle.
