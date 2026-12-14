"""Rehearse a post-write handoff on the same SQLite ledger in fresh processes."""
import fcntl
import json
import multiprocessing
import os
import subprocess
import sys

import pytest

from cgimg import http_sqlite_snapshot_verify as snapshot_verify
from cgimg import http_sqlite_rollback_permit as rollback_permit
from cgimg.http_accounts import ID_FIELD, MANAGED_FIELD
from cgimg.http_release import ReleaseGate
from cgimg.http_sqlite_backup import backup_ledger
from cgimg.http_sqlite_generation import (
    claim_generation, generation_status, pending_generations, record_managed_debit, record_submit_intent,
)
from cgimg.http_sqlite_ledger import LedgerUnavailable, SqliteLedger, initialize_isolated
from tests.test_http_account_export import _managed_row


def _publish_fixture_permit(gate, mode, revision):
    with gate._locked(fcntl.LOCK_EX):
        temporary = gate.path.with_name("test-permit")
        temporary.write_text(json.dumps({"version": 2, "target": gate._target, "mode": mode,
                                         "revision": revision}))
        temporary.replace(gate.path)


def _run_in_new_process(target, *args):
    process = multiprocessing.get_context("spawn").Process(target=target, args=args)
    process.start()
    try:
        process.join(timeout=5)
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.kill()
            process.join()
        process.close()


def _issue_rollback_permit(gate, identity, digest, *, revision="before-handoff"):
    result = subprocess.run([sys.executable, "-m", "cgimg.http_sqlite_rollback_permit", str(gate.ledger.parent),
                             "--permit-path", str(gate.path), "--ledger-id", identity.ledger_id,
                             "--batch", identity.batch_id, "--schema-version", str(identity.version),
                             "--expected-frozen-revision", revision, "--expect-state-sha256", digest],
                            capture_output=True, text=True, check=False, timeout=5)
    assert not result.stderr
    return result.returncode, json.loads(result.stdout)


def _write_pending_use(directory, identity, permit, account_id, now):
    ledger = SqliteLedger.open_guarded(directory, identity, permit)
    attempt = claim_generation(ledger, account_id, now + 20, clock=lambda: now + 1)
    assert record_submit_intent(ledger, attempt, clock=lambda: now + 2)
    assert record_managed_debit(ledger, attempt, clock=lambda: now + 3)


def _check_frozen_handoff(directory, identity, permit, stale_directory, latest_directory, now):
    live = SqliteLedger.open_guarded(directory, identity, permit)
    stale = SqliteLedger.open_readonly(stale_directory, identity)
    latest = SqliteLedger.open_readonly(latest_directory, identity)
    attempt, = pending_generations(live)
    status = generation_status(live, attempt)
    assert (status.submit_intent_at, status.confirmed_debit_at, status.outcome) == (now + 2, now + 3, None)
    assert pending_generations(latest) == [attempt]
    assert generation_status(latest, attempt) == status
    row = live.get_account(attempt.account_id)
    assert latest.get_account(attempt.account_id) == row
    assert row[MANAGED_FIELD]["quota_remaining"] == 2
    assert row[MANAGED_FIELD]["successful_images_total"] == 70
    with live._transaction() as db:
        held = db.execute("SELECT alias FROM held_aliases WHERE account_id = ? ORDER BY alias",
                          (attempt.account_id,)).fetchall()
    with latest._transaction() as db:
        assert held and db.execute("SELECT alias FROM held_aliases ORDER BY alias").fetchall() == held

    # A pre-write copy carries valid ledger metadata but lacks the frozen state.
    assert stale.identity == latest.identity == live.identity
    assert not pending_generations(stale) and generation_status(stale, attempt) is None
    assert stale.get_account(attempt.account_id)[MANAGED_FIELD]["quota_remaining"] == 3
    with pytest.raises(LedgerUnavailable, match="frozen"):
        live.insert_account({ID_FIELD: "unexpected-while-frozen"})


def _check_resumed_handoff(directory, identity, permit, stale_directory, now):
    live = SqliteLedger.open_guarded(directory, identity, permit)
    stale = SqliteLedger.open_guarded(stale_directory, identity, permit)
    with pytest.raises(LedgerUnavailable, match="frozen"):
        stale.insert_account({ID_FIELD: "unexpected-on-stale-copy"})
    attempt, = pending_generations(live)
    assert not record_submit_intent(live, attempt, clock=lambda: now + 4)
    assert claim_generation(live, attempt.account_id, now + 20, clock=lambda: now + 4) is None
    live.insert_account({ID_FIELD: "verified-replacement-write"})


def test_post_write_rollback_reopens_the_latest_ledger_in_a_new_process(tmp_path, monkeypatch):
    row, now = _managed_row(tmp_path, monkeypatch)
    directory = tmp_path / "live"
    source = initialize_isolated(directory, "synthetic-cutover")
    source.insert_account(row)
    stale_directory = tmp_path / "before-writes"
    backup_ledger(source, stale_directory)
    permit = tmp_path / "release" / "state.json"
    permit.parent.mkdir(mode=0o700)
    fixture_gate = ReleaseGate(permit, source.path, sqlite_identity=source.identity)
    fixture_gate.lock_path.touch(mode=0o600)
    fixture_gate.instance_path.touch(mode=0o600)
    _publish_fixture_permit(fixture_gate, "running", "first-writer")
    _run_in_new_process(_write_pending_use, directory, source.identity, permit, row[ID_FIELD], now)

    _publish_fixture_permit(fixture_gate, "frozen", "before-handoff")
    latest_directory = tmp_path / "after-freeze"
    latest = backup_ledger(source, latest_directory)
    _run_in_new_process(_check_frozen_handoff, directory, source.identity, permit, stale_directory,
                        latest_directory, now)

    digest = snapshot_verify.frozen_state_sha256(latest)
    with fixture_gate.instance(require_existing=True):
        assert _issue_rollback_permit(fixture_gate, source.identity, digest) == (
            1, {"blockers": ["release_instance_busy"]},
        )
    assert _issue_rollback_permit(fixture_gate, source.identity, digest, revision="wrong") == (
        1, {"blockers": ["frozen_permit_mismatch"]},
    )
    assert fixture_gate.snapshot()["revision"] == "before-handoff"
    status, report = _issue_rollback_permit(fixture_gate, source.identity, digest)
    assert status == 0 and report["mode"] == "running" and report["revision"] != "before-handoff"
    assert fixture_gate.snapshot()["revision"] == report["revision"]
    assert not fixture_gate.pending_path.exists()
    assert _issue_rollback_permit(fixture_gate, source.identity, digest) == (
        1, {"blockers": ["frozen_permit_mismatch"]},
    )
    _run_in_new_process(_check_resumed_handoff, directory, source.identity, permit, stale_directory, now)
    assert source.get_account("verified-replacement-write") == {ID_FIELD: "verified-replacement-write"}


def test_frozen_snapshot_detects_old_database_copied_to_original_path(tmp_path, capsys):
    active = tmp_path / "active"
    source = initialize_isolated(active, "synthetic-cutover")
    account = {ID_FIELD: "synthetic-account", "access_token": "synthetic-private"}
    source.insert_account(account)
    stale = backup_ledger(source, tmp_path / "stale")
    attempt = claim_generation(source, account[ID_FIELD], 20, clock=lambda: 1)
    assert record_submit_intent(source, attempt, clock=lambda: 2)
    frozen = backup_ledger(source, tmp_path / "frozen")
    permit = tmp_path / "release" / "state.json"
    permit.parent.mkdir(mode=0o700)
    gate = ReleaseGate(permit, source.path, sqlite_identity=source.identity)
    gate.lock_path.touch(mode=0o600)
    gate.instance_path.touch(mode=0o600)
    _publish_fixture_permit(gate, "frozen", "before-handoff")

    identity = ["--ledger-id", source.identity.ledger_id, "--batch", source.identity.batch_id,
                "--schema-version", str(source.identity.version)]
    assert snapshot_verify.main([str(frozen.path.parent), *identity]) == 0
    captured = json.loads(capsys.readouterr().out)
    assert captured["state_matches"] is None and captured["blockers"] == []
    check = [str(active), *identity, "--expect-state-sha256", captured["state_sha256"]]
    assert snapshot_verify.main(check) == 0
    assert json.loads(capsys.readouterr().out)["state_matches"] is True

    active.rename(tmp_path / "retained-original")
    stale.path.parent.rename(active)
    assert SqliteLedger.open_readonly(active, source.identity).get_account(account[ID_FIELD]) == account
    assert snapshot_verify.main(check) == 1
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["state_matches"] is False and report["blockers"] == ["frozen_snapshot_mismatch"]
    assert "synthetic-private" not in output and "synthetic-account" not in output
    assert _issue_rollback_permit(gate, source.identity, captured["state_sha256"]) == (
        1, {"blockers": ["frozen_snapshot_mismatch"]},
    )
    assert gate.snapshot()["mode"] == "frozen"


def test_rollback_holds_release_mutex_and_interrupted_publication_stays_frozen(tmp_path, monkeypatch):
    source = initialize_isolated(tmp_path / "live", "synthetic-cutover")
    permit = tmp_path / "release" / "state.json"
    permit.parent.mkdir(mode=0o700)
    gate = ReleaseGate(permit, source.path, sqlite_identity=source.identity)
    gate.lock_path.touch(mode=0o600)
    gate.instance_path.touch(mode=0o600)
    _publish_fixture_permit(gate, "frozen", "before-handoff")
    digest = snapshot_verify.frozen_state_sha256(source)

    def check_digest(ledger):
        with gate.lock_path.open("rb") as competing, pytest.raises(BlockingIOError):
            fcntl.flock(competing, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return snapshot_verify.frozen_state_sha256(ledger)

    def stop_after_replace(fd):
        if json.loads(permit.read_text())["mode"] == "running":
            raise OSError("synthetic directory sync failure")
        fsync(fd)

    fsync = os.fsync
    monkeypatch.setattr(rollback_permit, "frozen_state_sha256", check_digest)
    monkeypatch.setattr(os, "fsync", stop_after_replace)
    with pytest.raises(OSError, match="synthetic directory sync failure"):
        rollback_permit.authorize_same_ledger(source.path.parent, source.identity, permit,
                                              expected_frozen_revision="before-handoff",
                                              expected_state_sha256=digest)
    assert gate.pending_path.exists()
    assert gate.snapshot()["mode"] == "frozen"
    guarded = SqliteLedger.open_guarded(source.path.parent, source.identity, permit)
    with pytest.raises(LedgerUnavailable, match="frozen"):
        guarded.insert_account({ID_FIELD: "unexpected"})
