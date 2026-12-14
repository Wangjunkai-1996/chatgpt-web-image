"""Freeze a stopped JSON ledger for migration, preserving verified historical holds."""
import argparse
import fcntl
import json
from pathlib import Path
import re
import time
from uuid import uuid4

from cgimg.http_account_import_holds import SnapshotImportError, prepare_holds
from cgimg.http_account_migration import _inspect_snapshot
from cgimg.http_release import ReleaseGate


def freeze_json_snapshot(source, permit_path, *, expected_draining_revision, expected_sha256,
                         historical_holds=(), protected_leases=()):
    if not expected_draining_revision or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise SnapshotImportError("invalid_expected_snapshot")
    gate = ReleaseGate(permit_path, source)
    with gate.instance(require_existing=True), gate._locked(fcntl.LOCK_EX):
        old = gate._read()
        if old.get("mode") != "draining" or old.get("revision") != expected_draining_revision:
            raise SnapshotImportError("draining_json_permit_mismatch")
        report, rows = _inspect_snapshot(source, now=time.time())
        if report["sha256"] != expected_sha256:
            raise SnapshotImportError("snapshot_digest_mismatch")
        # The instance lock proves controlled writers exited. Every persistent
        # lease must have settled unknown usage and an explicit preserved hold.
        _, holds, protected_ids = prepare_holds(report, rows, historical_holds, protected_leases, source_frozen=True)
        frozen = {**old, "mode": "frozen", "revision": uuid4().hex}
        gate._publish_locked(frozen)
    return {"mode": frozen["mode"], "revision": frozen["revision"], "sha256": expected_sha256,
            "historical_holds": len(holds), "protected_leases": len(protected_ids)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_json", type=Path)
    parser.add_argument("--permit-path", type=Path, required=True)
    parser.add_argument("--expected-draining-revision", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--historical-hold", nargs=2, action="append", metavar=("DISPATCH_ID", "SEQ"), default=[])
    parser.add_argument("--protected-lease", nargs=3, action="append", metavar=("DISPATCH_ID", "LEASE_ID", "SEQ"),
                        default=[])
    args = parser.parse_args(argv)
    try:
        try:
            holds = [(account_id, int(seq)) for account_id, seq in args.historical_hold]
            protected = [(account_id, lease_id, int(seq)) for account_id, lease_id, seq in args.protected_lease]
        except ValueError:
            raise SnapshotImportError("invalid_historical_hold_selection") from None
        result = freeze_json_snapshot(args.source_json, args.permit_path, expected_sha256=args.sha256,
                                      expected_draining_revision=args.expected_draining_revision, historical_holds=holds,
                                      protected_leases=protected)
    except SnapshotImportError as exc:
        result = {"blockers": [str(exc)]}
    except BlockingIOError:
        result = {"blockers": ["release_instance_busy"]}
    except (OSError, ValueError, RuntimeError):
        result = {"blockers": ["json_freeze_unavailable"]}
    print(json.dumps(result, sort_keys=True))
    return int("blockers" in result)


if __name__ == "__main__":
    raise SystemExit(main())
