"""Retain startup work until the inherited release lock proves worker exit."""
from copy import deepcopy
import json
import subprocess
import sys
import time

import pytest

from cgimg.http_account_proof import Proof
from cgimg.http_accounts import ID_FIELD
from cgimg.http_event_log import image_event_log
from cgimg.http_managed_schema import M, receipt, timestamp
from cgimg.http_release import ReleaseGate
from cgimg.http_sqlite_generation import (
    block_generation_submission, claim_generation, generation_status, pending_generations, record_managed_debit,
    record_managed_rejection, record_submit_intent,
)
from cgimg.http_sqlite_ledger import LedgerUnavailable, SqliteLedger
from cgimg.http_sqlite_maintenance import claim_quota_recheck, complete_quota_recheck
from cgimg.http_sqlite_recovery import RecoverySummary, close_unknown_generation, recover_sqlite_instance
from cgimg.http_sqlite_schema import OPEN_ATTEMPT_TRIGGER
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
def test_restart_distinguishes_unknown_and_conflicting_evidence(scenario, tmp_path, evidence, blocked, outcome, failure):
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
    still_pending = evidence == "conflicted"
    closed_unknown = evidence == "unknown"
    log_dir = tmp_path / "events"
    with image_event_log(str(log_dir)), recover_sqlite_instance(ledger, clock=lambda: now + 121) as summary:
        assert summary == RecoverySummary(not_sent=0, rejected=int(outcome == "rejected"),
                                          used=int(outcome == "used"), pending=int(still_pending),
                                          closed_unknown=int(closed_unknown))
        assert pending_generations(ledger) == ([attempt] if still_pending else [])
        status = generation_status(ledger, attempt)
        assert (status.outcome, status.delivered, status.failure_code) == (
            outcome, None if outcome is None else False, failure)
        assert status.closed_unknown_at == (now + 121 if closed_unknown else None)
    if still_pending:
        event = json.loads((log_dir / "events.jsonl").read_text())
        assert event.pop("at")
        reason = "evidence_conflict" if evidence == "conflicted" else "submission_outcome_unknown"
        assert event == {"event": "image_attempt_recovery_hold", "attempt_id": attempt.attempt_id,
                         "hold_reason": reason}
    elif outcome:
        event = json.loads((log_dir / "events.jsonl").read_text())
        assert event.pop("at")
        assert event == {"event": "image_worker_settlement_recovered", "attempt_id": attempt.attempt_id,
                         "settlement": outcome}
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


def test_restart_releases_128_legacy_attempts_until_quota_is_verified(scenario, tmp_path):
    isolated, template, now = scenario
    attempts = []
    for i in range(128):
        row = deepcopy(template)
        email, user = f"account-{i}@example.test", f"synthetic-user-{i}"
        row.update({ID_FIELD: f"synthetic-account-{i}", "email": email, "user_id": user})
        row.update(access_token=f"synthetic-access-{i}", refresh_token=f"synthetic-refresh-{i}")
        row[M].update(account_id=i + 1, email=email, web_user_id=user)
        attempt = _claim(isolated, row, now)
        assert record_submit_intent(isolated, attempt, clock=lambda: now + 2)
        attempts.append(attempt)

    assert not close_unknown_generation(isolated, attempts[0], worker_exited=False, clock=lambda: now + 121)
    assert len(pending_generations(isolated)) == 128
    with isolated._transaction(write=True) as db:
        db.execute("DROP TRIGGER retain_open_attempt")
        db.execute("ALTER TABLE generation_attempts DROP COLUMN closed_unknown_at")
        db.execute(OPEN_ATTEMPT_TRIGGER.replace(" AND closed_unknown_at IS NULL", ""))

    permit = tmp_path / "legacy-release" / "state"
    permit.parent.mkdir(mode=0o700)
    gate = ReleaseGate(permit, isolated.path, sqlite_identity=isolated.identity)
    gate.lock_path.touch(mode=0o600)
    with gate.instance():
        pass
    _replace(permit, gate._target, "running")
    ledger = SqliteLedger.open_guarded(isolated.path.parent, isolated.identity, permit)
    with recover_sqlite_instance(ledger, clock=lambda: now + 121) as summary:
        assert summary.closed_unknown == 128
        assert summary.pending == 0
        assert pending_generations(ledger) == []
        for attempt in attempts:
            status = generation_status(ledger, attempt)
            assert status.closed_unknown_at == now + 121
            assert status.outcome is status.confirmed_debit_at is None
            managed = ledger.get_account(attempt.account_id)[M]
            assert managed["quota_remaining"] == 3
            assert managed["usage_balance_uncertain"]
            assert managed["successful_images_total"] == 70
            event, = receipt(managed)["recent_usage"]
            assert event["charge"] == "unknown"
        with ledger._transaction() as db:
            assert db.execute("SELECT count(*) FROM held_aliases").fetchone() == (0,)
        assert close_unknown_generation(ledger, attempts[0], worker_exited=True, clock=lambda: now + 122)
        assert not record_managed_debit(ledger, attempts[0], clock=lambda: now + 122)
        assert ledger.get_account(attempts[0].account_id)[M]["usage_revision"] == 91
        assert not claim_generation(ledger, attempts[0].account_id, now + 300, clock=lambda: now + 122)
        maintenance = claim_quota_recheck(ledger, clock=lambda: now + 122)
        assert maintenance is not None
        managed = ledger.get_account(maintenance.account_id)[M]
        proof = Proof(managed["web_user_id"], managed["email"], managed["workspace_id"], 2, timestamp(now + 900), 5)
        assert complete_quota_recheck(ledger, maintenance, proof, worker_exited=True, clock=lambda: now + 123)
        assert claim_generation(ledger, maintenance.account_id, now + 240, clock=lambda: now + 124)
    with recover_sqlite_instance(ledger, clock=lambda: now + 125) as summary:
        assert summary.closed_unknown == 0
        assert summary.not_sent == 1
        assert summary.pending == 0


def test_unknown_close_rolls_back_when_reservation_release_fails(scenario):
    ledger, row, now = scenario
    attempt = _claim(ledger, row, now)
    assert record_submit_intent(ledger, attempt, clock=lambda: now + 2)
    account_before = ledger.get_account(attempt.account_id)
    with ledger._transaction(write=True) as db:
        db.execute("""
            CREATE TRIGGER fail_release BEFORE DELETE ON reservations
            BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END
        """)
    with pytest.raises(LedgerUnavailable):
        close_unknown_generation(ledger, attempt, worker_exited=True, clock=lambda: now + 121)
    assert pending_generations(ledger) == [attempt]
    assert generation_status(ledger, attempt).closed_unknown_at is None
    assert ledger.get_account(attempt.account_id) == account_before
