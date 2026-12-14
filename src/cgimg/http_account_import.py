"""Import a verified snapshot into an isolated SQLite candidate."""
import argparse
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from cgimg.http_account_migration import _inspect_snapshot, _paused_historical_unknown
from cgimg.http_accounts import ID_FIELD, MANAGED_FIELD
from cgimg.http_managed_schema import _binding_aliases, nonblank, safe_int
from cgimg.http_managed_usage import receipt as usage_receipt
from cgimg.http_sqlite_backup import _sync, backup_ledger
from cgimg.http_sqlite_ledger import LedgerUnavailable, _DATABASE, _Occupied, _reserve_aliases, initialize_isolated


class SnapshotImportError(RuntimeError):
    """Import could not safely publish an offline candidate."""


def _verify_rows(candidate, rows, historical_holds=()):
    with candidate._transaction() as db:
        stored = db.execute("SELECT id FROM accounts ORDER BY ordinal").fetchall()
        aliases = set(db.execute("SELECT account_id, alias FROM aliases"))
        holds = set(db.execute("SELECT account_id, historical_seq, attempt_id FROM reservations"))
        held_aliases = set(db.execute("SELECT account_id, alias FROM held_aliases"))
        attempt = db.execute("SELECT 1 FROM generation_attempts LIMIT 1").fetchone()
    expected_ids = [(row[ID_FIELD],) for row in rows]
    expected_aliases = {(row[ID_FIELD], alias) for row in rows for alias in _binding_aliases(row)}
    held_ids = {account_id for account_id, _seq in historical_holds}
    expected_holds = {(account_id, seq, None) for account_id, seq in historical_holds}
    if stored != expected_ids or aliases != expected_aliases or attempt is not None:
        raise SnapshotImportError("account_inventory_mismatch")
    if holds != expected_holds or held_aliases != {pair for pair in expected_aliases if pair[0] in held_ids}:
        raise SnapshotImportError("historical_hold_inventory_mismatch")
    for row in rows:
        stored_row = candidate.get_account(row[ID_FIELD])
        if json.dumps(stored_row, sort_keys=True) != json.dumps(row, sort_keys=True):
            raise SnapshotImportError("account_payload_mismatch")


def _publish(candidate, target):
    # Exclusive mkdir rejects all existing targets, including empty directories.
    # The hard link publishes the verified main file without overwriting any path.
    target.mkdir(mode=0o700)
    database = target / _DATABASE
    linked = False
    try:
        os.link(candidate.path, database)
        linked = True
        _sync(target, directory=True)
        _sync(target.parent, directory=True)
    except OSError:
        if linked:
            database.unlink()
        target.rmdir()
        raise


def _validate_historical_holds(report, rows, selected, source_frozen):
    if not selected:
        if not report["ready"]:
            raise SnapshotImportError(",".join(report["blockers"]))
        return set()
    if source_frozen is not True:
        raise SnapshotImportError("historical_hold_requires_frozen_source")
    if report["blockers"] != ["uncertain_balance_requires_reconciliation"]:
        raise SnapshotImportError(",".join(report["blockers"]) or "historical_hold_selection_mismatch")
    requested = set()
    for pair in selected:
        if (not isinstance(pair, (tuple, list)) or len(pair) != 2
                or not nonblank(pair[0]) or not safe_int(pair[1], 1) or tuple(pair) in requested):
            raise SnapshotImportError("invalid_historical_hold_selection")
        requested.add(tuple(pair))

    confirmed = set()
    for row in rows:
        managed = row.get(MANAGED_FIELD, {})
        if managed.get("usage_balance_uncertain") is not True:
            continue
        events = usage_receipt(managed)["recent_usage"]
        if _paused_historical_unknown(row, managed, events):
            confirmed.add((row[ID_FIELD], events[-1]["seq"]))
    if (len(confirmed) != report["counts"]["uncertain_balances"] or requested != confirmed):
        raise SnapshotImportError("historical_hold_selection_mismatch")
    return requested


def import_isolated_snapshot(snapshot, target_directory, *, expected_sha256, batch_id,
                             historical_holds=(), source_frozen=False):
    """Verify the source digest, build privately, and return a redacted import report."""
    if not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise SnapshotImportError("invalid_expected_snapshot_digest")
    if not nonblank(batch_id):
        raise SnapshotImportError("invalid_import_batch")
    report, rows = _inspect_snapshot(snapshot, time.time())
    if report["sha256"] is None:
        raise SnapshotImportError(",".join(report["blockers"]))
    if report["sha256"] != expected_sha256:
        raise SnapshotImportError("snapshot_digest_mismatch")
    holds = _validate_historical_holds(report, rows, historical_holds, source_frozen)
    target = Path(target_directory).absolute()
    if os.path.lexists(target):
        raise SnapshotImportError("target_exists")
    try:
        with TemporaryDirectory(prefix=".cgimg-import-", dir=target.parent) as temporary:
            staging = Path(temporary)
            ledger = initialize_isolated(staging / "staging", batch_id)
            for row in rows:
                ledger.insert_account(row)
            if holds:
                try:
                    with ledger._transaction(write=True) as db:
                        for account_id, seq in sorted(holds):
                            _reserve_aliases(db, account_id, uuid4().hex, historical_seq=seq)
                except _Occupied:
                    raise SnapshotImportError("historical_hold_alias_conflict") from None
            candidate = backup_ledger(ledger, staging / "verified")
            _verify_rows(candidate, rows, holds)
            _publish(candidate, target)
            identity = candidate.identity
    except FileExistsError:
        raise SnapshotImportError("target_exists") from None
    except (LedgerUnavailable, OSError, ValueError, TypeError, OverflowError):
        raise SnapshotImportError("isolated_import_failed") from None
    return {**report, "ready": True, "blockers": [], "historical_holds": len(holds),
            "ledger_id": identity.ledger_id, "batch_id": identity.batch_id,
            "schema_version": identity.version}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("target_directory", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--batch", required=True)
    parser.add_argument("--source-frozen", action="store_true",
                        help="Confirm that old writers exited and the source snapshot is frozen")
    parser.add_argument("--historical-hold", nargs=2, action="append", metavar=("DISPATCH_ID", "SEQ"), default=[])
    args = parser.parse_args(argv)
    try:
        try:
            holds = [(account_id, int(seq)) for account_id, seq in args.historical_hold]
        except ValueError:
            raise SnapshotImportError("invalid_historical_hold_selection") from None
        report = import_isolated_snapshot(args.snapshot, args.target_directory, expected_sha256=args.sha256,
                                          batch_id=args.batch, historical_holds=holds, source_frozen=args.source_frozen)
    except SnapshotImportError as exc:
        report = {"ready": False, "blockers": [str(exc)]}
    print(json.dumps(report, sort_keys=True))
    return int(not report["ready"])


if __name__ == "__main__":
    raise SystemExit(main())
