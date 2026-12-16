"""Migrate settled unknown JSON leases without losing evidence or releasing aliases."""
from copy import deepcopy
from hashlib import sha256
import json

import pytest

from cgimg.http_account_freeze import freeze_json_snapshot
from cgimg.http_account_import import SnapshotImportError, import_isolated_snapshot, main as import_main
from cgimg.http_account_import_holds import LEASE_EVIDENCE_FIELD
from cgimg.http_accounts import ID_FIELD
from cgimg.http_managed_schema import L, M, _binding_aliases, timestamp
from cgimg.http_release import ReleaseGate
from cgimg.http_sqlite_backup import backup_ledger
from cgimg.http_sqlite_generation import claim_generation
from cgimg.http_sqlite_ledger import SCHEMA_VERSION, LedgerIdentity, LedgerUnavailable, SqliteLedger
from tests.test_http_sqlite_rollback import _publish_fixture_permit
from tests.test_http_sqlite_usage import scenario


@pytest.fixture
def protected(scenario, tmp_path):
    _, row, now = scenario
    row[M].update(state="quota_wait", usage_balance_uncertain=True, usage_revision=91,
                  recent_usage=[{"seq": 91, "at": timestamp(now), "outcome": "failure", "charge": "unknown",
                                 "stage": "poll", "code": "no_image",
                                 "diagnostic": {"id": "a" * 32, "stage": "poll", "code": "no_image"}}])
    row[L] = {"id": "protected-lease", "expires": now - 1, "purpose": "generate",
              "possibly_submitted": True, "diagnostic_id": "a" * 32, "usage_cycle": timestamp(now + 60)}
    snapshot, permit = tmp_path / "source.json", tmp_path / "permit" / "state.json"
    permit.parent.mkdir(mode=0o700)
    gate = ReleaseGate(permit, snapshot)
    snapshot.write_text(json.dumps({"version": 2, "accounts": [row]}))
    with gate.instance():
        running = gate.transition("running", initialize=True)
        draining = gate.transition("draining", revision=running)
    return row, snapshot, gate, draining


def _arguments(row, snapshot):
    snapshot.write_text(json.dumps({"version": 2, "accounts": [row]}))
    return dict(expected_sha256=sha256(snapshot.read_bytes()).hexdigest(),
                protected_leases=[(row[ID_FIELD], row[L]["id"], 91)])


@pytest.mark.parametrize("expiry", [-1, 120])
def test_import_freeze_backup_and_runtime_preserve_protected_lease(protected, tmp_path, capsys, expiry):
    row, snapshot, gate, draining = protected
    row[L]["expires"] += expiry + 1
    arguments = _arguments(row, snapshot)
    original = snapshot.read_bytes()
    with gate.instance(), pytest.raises(RuntimeError, match="release controller is active"):
        freeze_json_snapshot(snapshot, gate.path, expected_draining_revision=draining, **arguments)
    frozen = freeze_json_snapshot(snapshot, gate.path, expected_draining_revision=draining, **arguments)
    assert frozen["protected_leases"] == frozen["historical_holds"] == 1
    args = [str(snapshot), str(tmp_path / "candidate"), "--sha256", arguments["expected_sha256"],
            "--batch", "protected", "--source-frozen", "--protected-lease", row[ID_FIELD], row[L]["id"], "91"]
    assert import_main(args) == 0
    imported = json.loads(capsys.readouterr().out)
    assert imported["protected_leases"] == imported["historical_holds"] == 1
    assert imported["schema_version"] == SCHEMA_VERSION
    identity = LedgerIdentity(imported["ledger_id"], imported["batch_id"], imported["schema_version"])
    ledger = SqliteLedger.open_readonly(tmp_path / "candidate", identity)
    restored = backup_ledger(ledger, tmp_path / "backup")
    expected = deepcopy(row)
    expected[LEASE_EVIDENCE_FIELD] = expected.pop(L)
    assert ledger.get_account(row[ID_FIELD]) == restored.get_account(row[ID_FIELD]) == expected
    with restored._transaction() as db:
        assert db.execute("SELECT lease_id, historical_seq, attempt_id FROM reservations").fetchall() == [
            (row[L]["id"], 91, None)]
        assert {alias for alias, in db.execute("SELECT alias FROM held_aliases")} == _binding_aliases(row)
        assert db.execute("SELECT COUNT(*) FROM generation_attempts").fetchone() == (0,)
    guarded_gate = ReleaseGate(gate.path, restored.path, sqlite_identity=identity)
    _publish_fixture_permit(guarded_gate, "running", "restored")
    writer = SqliteLedger.open_guarded(restored.path.parent, identity, gate.path)
    assert not writer.release_reservation(row[ID_FIELD], row[L]["id"])
    with pytest.raises(LedgerUnavailable), writer._transaction(write=True) as db:
        db.execute("DELETE FROM reservations")
    for index, alias in enumerate(("email", "user_id", "access_token", "refresh_token")):
        competitor = {ID_FIELD: f"competitor-{index}", "access_token": f"other-{index}", alias: row[alias]}
        writer.insert_account(competitor)
        assert claim_generation(writer, competitor[ID_FIELD], row[L]["expires"] + 1000) is None
    assert snapshot.read_bytes() == original


@pytest.mark.parametrize("case", ["pending", "maintenance", "not_submitted", "debited", "rejected",
                                  "diagnostic", "sequence", "wrong_lease", "missing", "duplicate", "collision",
                                  "missing_event", "missing_diagnostic", "invalid_pending"])
def test_freeze_and_import_reject_the_same_incomplete_evidence(protected, tmp_path, case):
    row, snapshot, gate, draining = protected
    mutations = {"pending": ("usage_pending", True), "maintenance": ("purpose", "maintain"),
                 "not_submitted": ("possibly_submitted", False), "debited": ("usage_debited", True),
                 "rejected": ("submit_rejected", True), "diagnostic": ("diagnostic_id", "b" * 32),
                 "invalid_pending": ("usage_pending", 0)}
    if case in mutations:
        key, value = mutations[case]
        row[L][key] = value
    if case == "collision":
        row[LEASE_EVIDENCE_FIELD] = {"existing": "evidence"}
    if case == "missing_event":
        row[M]["recent_usage"] = []
    if case == "missing_diagnostic":
        row[M]["recent_usage"][-1].pop("diagnostic")
    arguments = _arguments(row, snapshot)
    if case == "sequence":
        arguments["protected_leases"][0] = (row[ID_FIELD], row[L]["id"], 90)
    if case == "wrong_lease":
        arguments["protected_leases"][0] = (row[ID_FIELD], "wrong", 91)
    if case == "missing":
        arguments["protected_leases"] = []
    if case == "duplicate":
        arguments["protected_leases"] *= 2
    original = snapshot.read_bytes()
    with pytest.raises(SnapshotImportError) as freeze_error:
        freeze_json_snapshot(snapshot, gate.path, expected_draining_revision=draining, **arguments)
    with pytest.raises(SnapshotImportError) as import_error:
        import_isolated_snapshot(snapshot, tmp_path / "candidate", batch_id="protected", source_frozen=True,
                                 **arguments)
    assert str(freeze_error.value) == str(import_error.value)
    assert gate.snapshot()["mode"] == "draining" and snapshot.read_bytes() == original
    assert not (tmp_path / "candidate").exists()


def test_source_digest_frozen_assertion_and_full_hold_selection_are_required(protected, tmp_path):
    row, snapshot, gate, draining = protected
    arguments = _arguments(row, snapshot)
    with pytest.raises(SnapshotImportError, match="requires_frozen_source"):
        import_isolated_snapshot(snapshot, tmp_path / "candidate", batch_id="protected", **arguments)
    arguments["expected_sha256"] = "0" * 64
    with pytest.raises(SnapshotImportError, match="snapshot_digest_mismatch"):
        freeze_json_snapshot(snapshot, gate.path, expected_draining_revision=draining, **arguments)
    with pytest.raises(SnapshotImportError, match="snapshot_digest_mismatch"):
        import_isolated_snapshot(snapshot, tmp_path / "candidate", batch_id="protected", source_frozen=True,
                                 **arguments)
    paused = deepcopy(row)
    paused.pop(L)
    paused.update({ID_FIELD: "paused", "user_id": "paused", "email": "paused@example.test",
                   "access_token": "paused", "refresh_token": "paused-refresh"})
    paused[M].update(account_id=8, web_user_id="paused", email="paused@example.test",
                     state="paused", desired_state="paused", next_check_at=None)
    snapshot.write_text(json.dumps({"version": 2, "accounts": [row, paused]}))
    arguments["expected_sha256"] = sha256(snapshot.read_bytes()).hexdigest()
    with pytest.raises(SnapshotImportError, match="historical_hold_selection_mismatch"):
        import_isolated_snapshot(snapshot, tmp_path / "candidate", batch_id="protected", source_frozen=True,
                                 **arguments)
    arguments["historical_holds"] = [(paused[ID_FIELD], 91)]
    frozen = freeze_json_snapshot(snapshot, gate.path, expected_draining_revision=draining, **arguments)
    result = import_isolated_snapshot(snapshot, tmp_path / "candidate", batch_id="protected", source_frozen=True,
                                      **arguments)
    assert frozen["historical_holds"] == result["historical_holds"] == 2
    assert frozen["protected_leases"] == result["protected_leases"] == 1


def test_protected_lease_alias_conflict_is_never_published(protected, tmp_path):
    row, snapshot, _, _ = protected
    conflicting = deepcopy(row)
    conflicting[ID_FIELD] = "conflicting"
    conflicting[M]["account_id"] = 8
    conflicting[L]["id"] = "conflicting-lease"
    snapshot.write_text(json.dumps({"version": 2, "accounts": [row, conflicting]}))
    digest = sha256(snapshot.read_bytes()).hexdigest()
    selected = [(r[ID_FIELD], r[L]["id"], 91) for r in (row, conflicting)]
    with pytest.raises(SnapshotImportError, match="historical_hold_alias_conflict"):
        import_isolated_snapshot(snapshot, tmp_path / "candidate", expected_sha256=digest, batch_id="conflict",
                                 source_frozen=True, protected_leases=selected)
    assert not (tmp_path / "candidate").exists()
