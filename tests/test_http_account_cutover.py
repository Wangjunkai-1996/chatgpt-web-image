"""Rehearse the first permit transfer against a verified local import."""
from dataclasses import replace
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from cgimg import http_account_cutover, http_accounts
from cgimg.http_account_import import import_isolated_snapshot
from cgimg.http_accounts import ID_FIELD, StoreUnavailable
from cgimg.http_release import ReleaseGate
from cgimg.http_sqlite_ledger import LedgerIdentity, LedgerUnavailable, SqliteLedger
from cgimg.http_sqlite_snapshot_verify import frozen_state_sha256


@pytest.fixture
def cutover(tmp_path, monkeypatch):
    source_directory = tmp_path / "json"
    source_directory.mkdir(mode=0o700)
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(source_directory))
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_BACKEND", "json")
    source = http_accounts._path()
    source.write_text(json.dumps({"version": 2, "accounts": [{ID_FIELD: "origin", "access_token": "private-fixture"}]}))
    permit = tmp_path / "release" / "state"
    permit.parent.mkdir(mode=0o700)
    monkeypatch.setenv("CGIMG_HTTP_RELEASE_STATE", str(permit))
    gate = ReleaseGate(permit, source)
    with gate.instance():
        running = gate.transition("running", initialize=True)
        draining = gate.transition("draining", revision=running)
        revision = gate.transition("frozen", revision=draining)
    directory = tmp_path / "candidate"
    report = import_isolated_snapshot(source, directory, expected_sha256=sha256(source.read_bytes()).hexdigest(),
                                      batch_id="isolated-cutover")
    identity = LedgerIdentity(report["ledger_id"], report["batch_id"], report["schema_version"])
    candidate = SqliteLedger.open_guarded(directory, identity, permit)
    checks = dict(expected_frozen_revision=revision, expected_sha256=report["sha256"],
                  expected_state_sha256=frozen_state_sha256(candidate))
    return gate, candidate, checks


def _run(gate, candidate, checks, *, source=None, identity=None):
    identity = identity or candidate.identity
    result = subprocess.run([sys.executable, "-m", "cgimg.http_account_cutover", str(source or gate.ledger),
                             str(candidate.path.parent), "--permit-path", str(gate.path),
                             "--expected-frozen-revision", checks["expected_frozen_revision"],
                             "--sha256", checks["expected_sha256"], "--ledger-id", identity.ledger_id,
                             "--batch", identity.batch_id, "--schema-version", str(identity.version),
                             "--expect-state-sha256", checks["expected_state_sha256"]],
                            capture_output=True, text=True, check=False, timeout=5)
    assert not result.stderr and "private-fixture" not in result.stdout
    return result.returncode, json.loads(result.stdout)


def test_cutover_checks_source_path_both_digests_revision_and_instance(cutover, tmp_path):
    gate, candidate, checks = cutover
    original_source = gate.ledger.read_bytes()
    original_permit = gate.path.read_bytes()
    with gate.instance(require_existing=True):
        assert _run(gate, candidate, checks) == (1, {"blockers": ["release_instance_busy"]})
    copied_source = tmp_path / "copy.json"
    copied_source.write_bytes(original_source)
    assert _run(gate, candidate, checks, source=copied_source) == (1, {"blockers": ["frozen_json_permit_mismatch"]})
    assert _run(gate, candidate, checks, identity=replace(candidate.identity, ledger_id="wrong")) == (
        1, {"blockers": ["sqlite_snapshot_unavailable"]},
    )
    for key, value, blocker in [
        ("expected_frozen_revision", "stale", "frozen_json_permit_mismatch"),
        ("expected_sha256", "0" * 64, "json_snapshot_mismatch"),
        ("expected_state_sha256", "0" * 64, "sqlite_snapshot_mismatch"),
    ]:
        assert _run(gate, candidate, {**checks, key: value}) == (1, {"blockers": [blocker]})
    assert gate.path.read_bytes() == original_permit

    code, report = _run(gate, candidate, checks)
    assert code == 0 and report["mode"] == "running" and report["revision"] != checks["expected_frozen_revision"]
    assert not gate.pending_path.exists()
    assert report["sha256"] == checks["expected_sha256"]
    assert report["state_sha256"] == checks["expected_state_sha256"]
    with pytest.raises(StoreUnavailable):
        http_accounts._save_all([])
    assert gate.ledger.read_bytes() == original_source
    assert candidate.get_account("origin")["access_token"] == "private-fixture"
    candidate.insert_account({ID_FIELD: "new"})
    assert _run(gate, candidate, checks) == (1, {"blockers": ["frozen_json_permit_mismatch"]})


@pytest.mark.parametrize("phase", ("before_replace", "before_directory_sync", "before_marker_removal"))
def test_interrupted_publication_blocks_both_backends(cutover, monkeypatch, phase):
    gate, candidate, checks = cutover
    digest_reader = http_account_cutover.frozen_state_sha256
    sync, unlink = os.fsync, Path.unlink
    synced_new_permit = False

    def verify_inside_lock(ledger):
        with gate.lock_path.open("rb") as rival, pytest.raises(BlockingIOError):
            fcntl.flock(rival, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return digest_reader(ledger)

    def interrupt(*_args):
        raise OSError("synthetic permit interruption")

    def sync_directory(fd):
        nonlocal synced_new_permit
        replaced = json.loads(gate.path.read_bytes())["mode"] == "running"
        if replaced and phase == "before_directory_sync":
            interrupt()
        sync(fd)
        if replaced:
            synced_new_permit = True

    def remove_marker(path, *args, **kwargs):
        if path == gate.pending_path:
            assert synced_new_permit
            interrupt()
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(http_account_cutover, "frozen_state_sha256", verify_inside_lock)
        fault.setattr(os, "fsync", sync_directory)
        if phase == "before_replace":
            fault.setattr(os, "replace", interrupt)
        elif phase == "before_marker_removal":
            fault.setattr(Path, "unlink", remove_marker)
        with pytest.raises(OSError, match="synthetic permit interruption"):
            http_account_cutover.authorize_cutover(gate.ledger, candidate.path.parent, candidate.identity,
                                                  gate.path, **checks)
    assert gate.pending_path.exists()
    assert json.loads(gate.path.read_bytes())["mode"] == ("frozen" if phase == "before_replace" else "running")
    gate = ReleaseGate(gate.path, gate.ledger)
    candidate = SqliteLedger.open_guarded(candidate.path.parent, candidate.identity, gate.path)
    assert gate.snapshot()["mode"] == candidate._write_gate.snapshot()["mode"] == "frozen"
    with pytest.raises(StoreUnavailable):
        http_accounts._save_all([])
    with pytest.raises(LedgerUnavailable, match="frozen"):
        candidate.insert_account({ID_FIELD: "blocked"})
    assert sha256(gate.ledger.read_bytes()).hexdigest() == checks["expected_sha256"]
    assert frozen_state_sha256(candidate) == checks["expected_state_sha256"]
