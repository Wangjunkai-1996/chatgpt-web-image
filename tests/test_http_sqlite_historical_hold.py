"""Offline proof that paused historical unknown balances preserve evidence and aliases."""
from copy import deepcopy
from hashlib import sha256
import json
import time

import pytest

from cgimg.http_account_export import SnapshotExportError, export_isolated_snapshot
from cgimg.http_account_cutover import authorize_cutover
from cgimg.http_account_freeze import freeze_json_snapshot
from cgimg.http_account_import import SnapshotImportError, import_isolated_snapshot, main as import_main
from cgimg.http_account_migration import _inspect_snapshot
from cgimg.http_accounts import ID_FIELD
from cgimg.http_managed_schema import M, timestamp
from cgimg.http_release import ReleaseGate
from cgimg.http_sqlite_backup import backup_ledger
from cgimg.http_sqlite_candidates import select_generation_candidates
from cgimg.http_sqlite_generation import claim_generation, pending_generations
from cgimg.http_sqlite_ledger import LedgerIdentity, LedgerUnavailable, SqliteLedger
from cgimg.http_sqlite_snapshot_verify import frozen_state_sha256
from tests.test_http_sqlite_rollback import _publish_fixture_permit
from tests.test_http_sqlite_usage import scenario


def test_rehearsal_preserves_paused_history_and_blocks_all_shared_aliases(scenario, tmp_path, capsys):
    _, original, now = scenario
    accounts = []
    competitors = []
    expected_aliases = set()
    for source_id in (7, 8):
        account_id = f"paused-{source_id}"
        row = deepcopy(original)
        row.update({ID_FIELD: account_id, "email": f"legacy-{source_id}@example.test",
                    "user_id": f"legacy-{source_id}", "access_token": f"access-{source_id}",
                    "refresh_token": f"refresh-{source_id}", "id_token": f"id-token-{source_id}"})
        at = timestamp(now - 1)
        row[M].update(account_id=source_id, email=f"managed-{source_id}@example.test",
                      web_user_id=f"managed-{source_id}", state="paused", desired_state="paused",
                      next_check_at=None, quota_remaining=None, usage_balance_uncertain=True,
                      usage_revision=91, last_used_at=at, recent_usage=[
                          {"seq": 91, "at": at, "outcome": "failure", "charge": "unknown",
                           "stage": "poll", "code": "upstream_timeout"},
                      ])
        accounts.append(row)
        expected_aliases.update((account_id, alias) for alias in (
            f"id:{account_id}", f"email:legacy-{source_id}@example.test", f"identity:legacy-{source_id}",
            f"email:managed-{source_id}@example.test", f"identity:managed-{source_id}",
            *(f"token:{sha256(row[key].encode()).hexdigest()}" for key in
              ("access_token", "refresh_token", "id_token")),
        ))
        for index, shared in enumerate((
            {"user_id": row["user_id"]}, {"email": row["email"].upper()},
            {"user_id": row[M]["web_user_id"]}, {"email": row[M]["email"].upper()},
            {"access_token": row["access_token"]}, {"refresh_token": row["refresh_token"]},
            {"id_token": row["id_token"]},
        )):
            competitor = f"ordinary-{source_id}-{index}"
            competitors.append({ID_FIELD: competitor, "access_token": competitor, **shared})

    outside = {ID_FIELD: "independent", "access_token": "independent"}
    snapshot = tmp_path / "fixture.json"
    content = json.dumps({"version": 2, "accounts": accounts + competitors + [outside]}).encode()
    snapshot.write_bytes(content)
    report, _ = _inspect_snapshot(snapshot, now)
    assert report["counts"]["paused_historical_unknown_balances"] == 2
    assert report["blockers"] == ["uncertain_balance_requires_reconciliation"]
    blocked = tmp_path / "blocked-import"
    with pytest.raises(SnapshotImportError, match="uncertain_balance_requires_reconciliation"):
        import_isolated_snapshot(snapshot, blocked, expected_sha256=report["sha256"], batch_id="fixture")
    assert not blocked.exists()

    holds = [(row[ID_FIELD], 91) for row in accounts]
    arguments = {"expected_sha256": report["sha256"], "batch_id": "fixture"}
    for selections, frozen, reason in (
        (holds, False, "historical_hold_requires_frozen_source"),
        (holds[:1], True, "historical_hold_selection_mismatch"),
        (holds + [(outside[ID_FIELD], 91)], True, "historical_hold_selection_mismatch"),
        (holds[:1] + [(holds[1][0], 90)], True, "historical_hold_selection_mismatch"),
        (holds + holds[:1], True, "invalid_historical_hold_selection"),
    ):
        with pytest.raises(SnapshotImportError, match=reason):
            import_isolated_snapshot(snapshot, blocked, historical_holds=selections, source_frozen=frozen,
                                     **arguments)
        assert not blocked.exists()

    directory = tmp_path / "imported"
    args = [str(snapshot), str(directory), "--sha256", report["sha256"], "--batch", "fixture", "--source-frozen"]
    for account_id, seq in holds:
        args.extend(("--historical-hold", account_id, str(seq)))
    assert import_main(args) == 0
    imported = json.loads(capsys.readouterr().out)
    assert imported["ready"] and not imported["blockers"] and imported["historical_holds"] == 2
    assert imported["counts"] == report["counts"]
    assert all(row[ID_FIELD] not in json.dumps(imported) for row in accounts)
    identity = LedgerIdentity(imported["ledger_id"], imported["batch_id"], imported["schema_version"])
    ledger = SqliteLedger.open_readonly(directory, identity)
    assert not pending_generations(ledger)

    restored = backup_ledger(ledger, tmp_path / "restored")
    with restored._transaction() as db:
        assert set(db.execute("SELECT account_id, alias FROM held_aliases")) == expected_aliases
        assert db.execute("SELECT account_id, historical_seq FROM reservations WHERE attempt_id IS NULL"
                          " ORDER BY account_id").fetchall() == holds
        leases = db.execute("SELECT account_id, lease_id FROM reservations").fetchall()
        assert db.execute("SELECT COUNT(*) FROM generation_attempts").fetchone() == (0,)
    for row in accounts:
        assert restored.get_account(row[ID_FIELD]) == row
    selected = select_generation_candidates(restored, 32, deadline=time.monotonic() + 5, clock=lambda: now)
    assert [candidate.account_id for candidate in selected] == [outside[ID_FIELD]]
    # The new writer uses the same schema and sees the durable holds after restoring the backup.
    permit = tmp_path / "permit" / "state.json"
    permit.parent.mkdir(mode=0o700)
    gate = ReleaseGate(permit, restored.path, sqlite_identity=identity)
    gate.lock_path.touch(mode=0o600)
    _publish_fixture_permit(gate, "running", "restored")
    writer = SqliteLedger.open_guarded(restored.path.parent, identity, permit)
    for row in competitors:
        assert claim_generation(writer, row[ID_FIELD], now + 120, clock=lambda: now) is None
    for account_id, lease_id in leases:
        assert not writer.release_reservation(account_id, lease_id)
    with pytest.raises(LedgerUnavailable), writer._transaction(write=True) as db:
        db.execute("DELETE FROM reservations")
    assert claim_generation(writer, outside[ID_FIELD], now + 120, clock=lambda: now)
    with pytest.raises(SnapshotExportError, match="unrepresentable_sqlite_state"):
        export_isolated_snapshot(restored, tmp_path / "lossy-export.json")
    assert snapshot.read_bytes() == content

    # The normal JSON live freeze rejects any uncertain balance. Stop the
    # old instance and require the same exact snapshot and hold selection.
    source_gate = ReleaseGate(permit, snapshot)
    permit.unlink()
    with source_gate.instance():
        running = source_gate.transition("running", initialize=True)
        draining = source_gate.transition("draining", revision=running)
    freeze_args = dict(expected_draining_revision=draining, expected_sha256=report["sha256"])
    with pytest.raises(SnapshotImportError, match="uncertain_balance_requires_reconciliation"):
        freeze_json_snapshot(snapshot, permit, **freeze_args)
    with pytest.raises(SnapshotImportError, match="historical_hold_selection_mismatch"):
        freeze_json_snapshot(snapshot, permit, historical_holds=holds[:1], **freeze_args)
    with pytest.raises(SnapshotImportError, match="snapshot_digest_mismatch"):
        freeze_json_snapshot(snapshot, permit, historical_holds=holds,
                             **{**freeze_args, "expected_sha256": "0" * 64})
    assert source_gate.snapshot()["mode"] == "draining"
    frozen = freeze_json_snapshot(snapshot, permit, historical_holds=holds, **freeze_args)
    assert frozen["mode"] == "frozen" and frozen["historical_holds"] == 2
    resumed = authorize_cutover(snapshot, directory, identity, permit, expected_frozen_revision=frozen["revision"],
                                expected_sha256=report["sha256"], expected_state_sha256=frozen_state_sha256(ledger))
    assert resumed["mode"] == "running"
    with pytest.raises(LedgerUnavailable, match="frozen"):
        writer.insert_account({ID_FIELD: "wrong-location"})
    assert snapshot.read_bytes() == content

    conflicting_snapshot = tmp_path / "conflicting.json"
    accounts[1]["refresh_token"] = accounts[0]["refresh_token"]
    conflicting_snapshot.write_text(json.dumps({"version": 2, "accounts": accounts}))
    conflicting_digest = sha256(conflicting_snapshot.read_bytes()).hexdigest()
    with pytest.raises(SnapshotImportError, match="^historical_hold_alias_conflict$"):
        import_isolated_snapshot(conflicting_snapshot, blocked, historical_holds=holds, source_frozen=True,
                                 expected_sha256=conflicting_digest, batch_id="fixture")
    assert not blocked.exists()
