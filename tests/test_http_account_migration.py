"""Migration preflight uses only the explicitly supplied offline snapshot."""
from hashlib import sha256
import json
import os

import pytest

from cgimg import http_account_import as offline_import, http_accounts, http_managed
from cgimg.http_account_migration import _inspect_snapshot, preflight_snapshot
from cgimg.http_sqlite_ledger import LedgerIdentity, LedgerUnavailable, SqliteLedger


def test_missing_snapshot_and_empty_pool_are_distinct(tmp_path, monkeypatch):
    live = tmp_path / "configured-live-directory"
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(live))
    snapshot = tmp_path / "explicit.json"
    missing = preflight_snapshot(snapshot)
    assert missing["blockers"] == ["snapshot_missing"] and missing["counts"] is None
    assert not missing["empty_pool"] and not missing["ready"]
    snapshot.write_text('{"version":2,"accounts":[]}')
    empty = preflight_snapshot(snapshot)
    assert empty["empty_pool"] and empty["ready"] and empty["format"] == "v2"
    assert empty["counts"]["accounts"] == 0 and list(tmp_path.iterdir()) == [snapshot]
    snapshot.write_text('{"version":2,"accounts":[{"_cgimg_http_id":"persisted"}]}')
    logical_empty = preflight_snapshot(snapshot)
    assert logical_empty["ready"] and logical_empty["empty_pool"]
    assert logical_empty["counts"]["accounts"] == 1


def test_legacy_normalization_only_mutates_memory(tmp_path):
    snapshot = tmp_path / "legacy.json"
    content = b'{"access_token":"private-synthetic","vendor_extension":[null,0,{}]}'
    snapshot.write_bytes(content)
    report, rows = _inspect_snapshot(snapshot, 1)
    assert report["format"] == "legacy" and report["sha256"] == sha256(content).hexdigest()
    assert report["blockers"] == ["ordinary_id_mapping_required"]
    assert report["counts"]["ordinary_accounts_missing_id"] == 1
    assert rows == [{"access_token": "private-synthetic", "vendor_extension": [None, 0, {}], "user_id": ""}]
    assert "private-synthetic" not in json.dumps(report)
    assert snapshot.read_bytes() == content and list(tmp_path.iterdir()) == [snapshot]


@pytest.mark.parametrize(("content", "blocker"), [
    (b'{"version":2,"accounts":[{"private":"x","private":"y"}]}', "duplicate_json_key"),
    (b'{"version":2,"accounts":[{"unknown":NaN}]}', "non_finite_number"),
    (b'{"version":2,"accounts":[{"unknown":1e999}]}', "non_finite_number"),
    (b'{"version":true,"accounts":[]}', "unsupported_snapshot_version"),
    (b'{"version":2,"accounts":[],"unknown":1}', "unsupported_snapshot_metadata"),
    (b'{"version":2,"accounts":[null]}', "invalid_snapshot_shape"),
    (b'{"version":2,"accounts":[{"unknown":"\\ud800"}]}', "invalid_snapshot_json"),
    (b'{"private"', "invalid_snapshot_json"),
])
def test_invalid_content_has_a_fixed_redacted_blocker(tmp_path, content, blocker):
    snapshot = tmp_path / "invalid.json"
    snapshot.write_bytes(content)
    report = preflight_snapshot(snapshot)
    assert report["blockers"] == [blocker]
    assert not report["ready"] and not report["empty_pool"]
    assert "private" not in json.dumps(report) and str(snapshot) not in json.dumps(report)


def test_explicit_path_must_be_a_readable_regular_file(tmp_path):
    snapshot = tmp_path / "fifo"
    os.mkfifo(snapshot)
    assert preflight_snapshot(snapshot)["blockers"] == ["snapshot_not_regular"]
    symlink = tmp_path / "alias"
    symlink.symlink_to(snapshot)
    assert preflight_snapshot(symlink)["blockers"] == ["snapshot_unreadable"]


def test_duplicate_dispatch_ids_and_lease_ambiguity_are_reported(tmp_path):
    snapshot = tmp_path / "v2.json"
    rows = [{"_cgimg_http_id": "same-id", "_cgimg_http_lease": {"id": "shared", "expires": 11}},
            {"_cgimg_http_id": "same-id", "_cgimg_http_lease": {"id": "shared", "expires": 10}},
            {"_cgimg_http_id": "third", "_cgimg_http_lease": {"id": "bad", "expires": True}}]
    snapshot.write_text(json.dumps({"version": 2, "accounts": rows}))
    report = preflight_snapshot(snapshot, now=10)
    assert report["blockers"] == [
        "duplicate_dispatch_id", "duplicate_lease_id", "invalid_lease", "lease_requires_reconciliation",
    ]
    assert report["counts"]["active_leases"] == report["counts"]["expired_leases"] == 1
    assert report["counts"]["invalid_leases"] == 1
    assert "same-id" not in json.dumps(report)


def test_retains_success_checkpoint_history_and_pending_usage(tmp_path, monkeypatch):
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path / "test-ledger"))
    http_managed.receive("source-secret", 7, {
        "expected_target_instance": "image", "operation_id": "00000000-0000-4000-8000-000000000001",
        "managed_revision": 1, "desired_state": "paused", "reason": "operator_pause", "permanent": False,
    }, b"x" * 32)
    row, = http_accounts._read_all(migrate=False)
    when = "2026-12-14T00:00:00Z"
    row[http_accounts.MANAGED_FIELD].update(
        usage_balance_uncertain=True, usage_revision=101, successful_images_total=65,
        successful_images_through_seq=100, last_used_at=when,
        recent_usage=[{"seq": 101, "at": when, "outcome": "success", "charge": "used"}],
    )
    row["_cgimg_http_lease"] = {"id": "lease-secret", "expires": 5, "usage_pending": True,
                               "possibly_submitted": True}
    snapshot = tmp_path / "v2.json"
    snapshot.write_text(json.dumps({"version": 2, "accounts": [row]}))
    original = snapshot.read_bytes()
    report, preserved = _inspect_snapshot(snapshot, 10)
    assert report["counts"]["historical_successful_images"] == 66
    assert report["counts"]["historical_usage_events"] == 1
    assert report["counts"]["expired_leases"] == report["counts"]["pending_usage"] == 1
    assert report["counts"]["uncertain_balances"] == 1
    assert report["blockers"] == ["lease_requires_reconciliation", "uncertain_balance_requires_reconciliation"]
    assert preserved == [row] and snapshot.read_bytes() == original
    assert "source-secret" not in json.dumps(report) and "lease-secret" not in json.dumps(report)

    clean = tmp_path / "clean.json"
    row.pop("_cgimg_http_lease")
    row[http_accounts.MANAGED_FIELD].pop("usage_balance_uncertain")
    clean.write_text(json.dumps({"version": 2, "accounts": [row]}))
    target = tmp_path / "candidate"
    report = offline_import.import_isolated_snapshot(
        clean, target, expected_sha256=sha256(clean.read_bytes()).hexdigest(), batch_id="managed-rehearsal",
    )
    identity = LedgerIdentity(report["ledger_id"], report["batch_id"], report["schema_version"])
    assert SqliteLedger.open_readonly(target, identity).get_account(row[http_accounts.ID_FIELD]) == row
    assert report["counts"]["historical_successful_images"] == 66
    assert snapshot.read_bytes() == original


def _synthetic_snapshot(tmp_path):
    snapshot = tmp_path / "source.json"
    rows = [{"_cgimg_http_id": "z", "access_token": "credential-synthetic", "extension": [None, 0]},
            {"_cgimg_http_id": "a", "access_token": "credential-synthetic", "quota": 0}]
    snapshot.write_text(json.dumps({"version": 2, "accounts": rows}))
    return snapshot, sha256(snapshot.read_bytes()).hexdigest(), rows


def test_paused_historical_unknown_balance_is_classified_but_still_blocked(tmp_path, monkeypatch):
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path / "accounts"))
    http_managed.receive("synthetic-source", 8, {
        "expected_target_instance": "image", "operation_id": "00000000-0000-4000-8000-000000000001",
        "managed_revision": 1, "desired_state": "paused", "reason": "operator_pause", "permanent": False,
    }, b"x" * 32)
    row, = http_accounts._read_all(migrate=False)
    managed = row[http_accounts.MANAGED_FIELD]
    at = "2026-12-14T00:00:00Z"
    managed.update(usage_balance_uncertain=True, usage_revision=9, last_used_at=at, recent_usage=[
        {"seq": 9, "at": at, "outcome": "failure", "charge": "unknown", "stage": "poll",
         "code": "upstream_timeout"},
    ])
    snapshot = tmp_path / "rehearsal.json"
    snapshot.write_text(json.dumps({"version": 2, "accounts": [row]}))
    report, rows = _inspect_snapshot(snapshot, 10)
    assert report["counts"]["uncertain_balances"] == report["counts"]["paused_historical_unknown_balances"] == 1
    assert report["blockers"] == ["uncertain_balance_requires_reconciliation"]
    assert rows == [row]
    with pytest.raises(offline_import.SnapshotImportError, match="uncertain_balance_requires_reconciliation"):
        offline_import.import_isolated_snapshot(
            snapshot, tmp_path / "candidate", expected_sha256=report["sha256"], batch_id="rehearsal",
        )

    row["_cgimg_http_lease"] = {"id": "old", "expires": 5, "possibly_submitted": True}
    snapshot.write_text(json.dumps({"version": 2, "accounts": [row]}))
    report = preflight_snapshot(snapshot, now=10)
    assert report["counts"]["uncertain_balances"] == report["counts"]["expired_leases"] == 1
    assert report["counts"]["paused_historical_unknown_balances"] == 0


def test_import_reads_back_order_aliases_and_exact_payload(tmp_path):
    snapshot, digest, rows = _synthetic_snapshot(tmp_path)
    target = tmp_path / "candidate"
    report = offline_import.import_isolated_snapshot(snapshot, target, expected_sha256=digest, batch_id="rehearsal")
    assert report["sha256"] == digest and report["counts"]["accounts"] == 2
    assert "credential-synthetic" not in json.dumps(report)
    identity = LedgerIdentity(report["ledger_id"], report["batch_id"], report["schema_version"])
    ledger = SqliteLedger.open_readonly(target, identity)
    assert [ledger.get_account(account) for account in ("z", "a")] == rows
    with ledger._transaction() as db:
        assert db.execute("SELECT id FROM accounts ORDER BY ordinal").fetchall() == [("z",), ("a",)]
        assert db.execute("SELECT COUNT(*) FROM aliases").fetchone() == (4,)
        assert not db.execute("SELECT 1 FROM reservations").fetchone()
    assert sha256(snapshot.read_bytes()).hexdigest() == digest


def test_import_blocks_digest_changes_and_existing_empty_target(tmp_path):
    snapshot, digest, _ = _synthetic_snapshot(tmp_path)
    target = tmp_path / "candidate"
    target.mkdir()
    marker = target.stat().st_ino
    with pytest.raises(offline_import.SnapshotImportError, match="^target_exists$"):
        offline_import.import_isolated_snapshot(snapshot, target, expected_sha256=digest, batch_id="rehearsal")
    assert target.stat().st_ino == marker and not list(target.iterdir())

    other_target = tmp_path / "new"
    snapshot.write_bytes(snapshot.read_bytes() + b"\n")
    with pytest.raises(offline_import.SnapshotImportError, match="^snapshot_digest_mismatch$"):
        offline_import.import_isolated_snapshot(snapshot, other_target, expected_sha256=digest, batch_id="rehearsal")
    assert not other_target.exists()


def test_import_refuses_unmapped_identity(tmp_path):
    snapshot = tmp_path / "source.json"
    snapshot.write_text('{"access_token":"credential-synthetic"}')
    target = tmp_path / "candidate"
    with pytest.raises(offline_import.SnapshotImportError, match="^ordinary_id_mapping_required$"):
        offline_import.import_isolated_snapshot(
            snapshot, target, expected_sha256=sha256(snapshot.read_bytes()).hexdigest(), batch_id="rehearsal",
        )
    assert list(tmp_path.iterdir()) == [snapshot]


def test_import_failure_after_first_row_leaves_no_candidate(tmp_path, monkeypatch):
    snapshot, digest, _ = _synthetic_snapshot(tmp_path)
    target = tmp_path / "candidate"
    insert_account = SqliteLedger.insert_account

    def fail_second(ledger, row):
        if row["_cgimg_http_id"] == "a":
            assert ledger.get_account("z") is not None
            raise LedgerUnavailable("synthetic error with sensitive details")
        return insert_account(ledger, row)

    monkeypatch.setattr(SqliteLedger, "insert_account", fail_second)
    with pytest.raises(offline_import.SnapshotImportError, match="^isolated_import_failed$"):
        offline_import.import_isolated_snapshot(snapshot, target, expected_sha256=digest, batch_id="rehearsal")
    assert list(tmp_path.iterdir()) == [snapshot]


def test_import_never_replaces_a_directory_created_during_staging(tmp_path, monkeypatch):
    snapshot, digest, _ = _synthetic_snapshot(tmp_path)
    target = tmp_path / "candidate"
    verify_rows = offline_import._verify_rows

    def finish_with_conflict(candidate, rows, holds):
        verify_rows(candidate, rows, holds)
        target.mkdir()
        (target / "concurrent-owner").write_text("keep this")

    monkeypatch.setattr(offline_import, "_verify_rows", finish_with_conflict)
    with pytest.raises(offline_import.SnapshotImportError, match="^target_exists$"):
        offline_import.import_isolated_snapshot(snapshot, target, expected_sha256=digest, batch_id="rehearsal")
    assert [path.name for path in target.iterdir()] == ["concurrent-owner"]
