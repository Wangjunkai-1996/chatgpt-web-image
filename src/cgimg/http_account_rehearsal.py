"""Exercise import and rollback with an explicit private rehearsal snapshot."""
import argparse
import json
from pathlib import Path
from time import monotonic

from cgimg.http_account_export import SnapshotExportError, export_isolated_snapshot
from cgimg.http_account_import import SnapshotImportError, import_isolated_snapshot
from cgimg.http_account_migration import preflight_snapshot
from cgimg.http_sqlite_ledger import LedgerIdentity, LedgerUnavailable, SqliteLedger


def rehearse_round_trip(snapshot, work_directory, *, expected_sha256, batch_id):
    """Use a fresh directory and return report identifiers, counts and timings."""
    directory = Path(work_directory)
    directory.mkdir(mode=0o700)
    start = monotonic()
    imported = import_isolated_snapshot(snapshot, directory / "candidate", expected_sha256=expected_sha256,
                                        batch_id=batch_id)
    imported_at = monotonic()
    identity = LedgerIdentity(imported["ledger_id"], imported["batch_id"], imported["schema_version"])
    reopened = SqliteLedger.open_readonly(directory / "candidate", identity)
    exported = export_isolated_snapshot(reopened, directory / "rollback.json")
    exported_at = monotonic()
    verified = import_isolated_snapshot(directory / "rollback.json", directory / "rollback-check",
                                        expected_sha256=exported["sha256"], batch_id=batch_id)
    if not (imported["counts"] == exported["counts"] == verified["counts"]):
        raise SnapshotExportError("round_trip_inventory_mismatch")
    return {
        "ready": True, "imported": imported, "exported": exported,
        "reimported_ledger_id": verified["ledger_id"],
        "elapsed_ms": {
            "import": round((imported_at - start) * 1000, 2),
            "reopen_and_export": round((exported_at - imported_at) * 1000, 2),
            "reimport": round((monotonic() - exported_at) * 1000, 2),
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    preflight = commands.add_parser("preflight", help="report snapshot blockers without writing")
    preflight.add_argument("snapshot", type=Path)
    round_trip = commands.add_parser("round-trip", help="verify import, reopen, export and reimport")
    round_trip.add_argument("snapshot", type=Path)
    round_trip.add_argument("work_directory", type=Path)
    round_trip.add_argument("--sha256", required=True)
    round_trip.add_argument("--batch", required=True)
    args = parser.parse_args()
    if args.action == "preflight":
        report = preflight_snapshot(args.snapshot)
    else:
        try:
            report = rehearse_round_trip(args.snapshot, args.work_directory, expected_sha256=args.sha256,
                                         batch_id=args.batch)
        except (SnapshotImportError, SnapshotExportError) as exc:
            report = {"ready": False, "blockers": [str(exc)]}
        except FileExistsError:
            report = {"ready": False, "blockers": ["rehearsal_directory_exists"]}
        except (LedgerUnavailable, OSError):
            report = {"ready": False, "blockers": ["rehearsal_unavailable"]}
    print(json.dumps(report, ensure_ascii=True))
    return 0 if report["ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
