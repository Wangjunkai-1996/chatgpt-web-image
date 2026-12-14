"""Publish a verified SQLite permit after the JSON instance has stopped."""
import argparse
import fcntl
from hashlib import sha256
import json
from pathlib import Path
import re
from uuid import uuid4

from cgimg.http_account_migration import _read_snapshot, _SnapshotIssue
from cgimg.http_release import ReleaseGate
from cgimg.http_sqlite_ledger import LedgerIdentity, LedgerUnavailable, SqliteLedger
from cgimg.http_sqlite_snapshot_verify import frozen_state_sha256


class CutoverError(RuntimeError):
    """A fixed operator error code for a refused cutover."""


def authorize_cutover(source, target_directory, identity, permit_path, *, expected_frozen_revision,
                      expected_sha256, expected_state_sha256):
    if not isinstance(expected_frozen_revision, str) or not expected_frozen_revision.strip():
        raise CutoverError("invalid_expected_frozen_revision")
    for digest in (expected_sha256, expected_state_sha256):
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise CutoverError("invalid_expected_digest")

    source = Path(source).absolute()
    source_gate = ReleaseGate(permit_path, source)
    candidate = SqliteLedger.open_guarded(Path(target_directory).resolve(), identity, permit_path)
    target_gate = candidate._write_gate
    if source_gate.ledger.parent in (source_gate.path.parent, candidate.path.parent):
        raise CutoverError("cutover_directories_must_be_separate")

    with source_gate.instance(require_existing=True), source_gate._locked(fcntl.LOCK_EX):
        old = source_gate._read()
        if old.get("mode") != "frozen" or old.get("revision") != expected_frozen_revision:
            raise CutoverError("frozen_json_permit_mismatch")
        if frozen_state_sha256(candidate) != expected_state_sha256:
            raise CutoverError("sqlite_snapshot_mismatch")
        try:
            source_digest = sha256(_read_snapshot(source)).hexdigest()
        except _SnapshotIssue as exc:
            raise CutoverError(str(exc)) from None
        if source_digest != expected_sha256:
            raise CutoverError("json_snapshot_mismatch")
        state = {"version": 2, "target": target_gate._target, "mode": "running", "revision": uuid4().hex}
        target_gate._publish_locked(state)
    return {"revision": state["revision"], "mode": state["mode"], "sha256": expected_sha256,
            "state_sha256": expected_state_sha256, "ledger_id": identity.ledger_id,
            "batch_id": identity.batch_id, "schema_version": identity.version}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_json", type=Path, help="Exact JSON ledger path recorded in the frozen permit")
    parser.add_argument("sqlite_directory", type=Path)
    parser.add_argument("--permit-path", required=True, type=Path)
    parser.add_argument("--expected-frozen-revision", required=True)
    parser.add_argument("--sha256", required=True, help="Source SHA-256 from the verified import")
    parser.add_argument("--ledger-id", required=True)
    parser.add_argument("--batch", required=True)
    parser.add_argument("--schema-version", required=True, type=int)
    parser.add_argument("--expect-state-sha256", required=True, help="State SHA-256 from the verified SQLite candidate")
    args = parser.parse_args(argv)
    identity = LedgerIdentity(args.ledger_id, args.batch, args.schema_version)
    try:
        report = authorize_cutover(args.source_json, args.sqlite_directory, identity, args.permit_path,
                                   expected_frozen_revision=args.expected_frozen_revision, expected_sha256=args.sha256,
                                   expected_state_sha256=args.expect_state_sha256)
    except CutoverError as exc:
        report = {"blockers": [str(exc)]}
    except BlockingIOError:
        report = {"blockers": ["release_instance_busy"]}
    except LedgerUnavailable:
        report = {"blockers": ["sqlite_snapshot_unavailable"]}
    except (OSError, ValueError, RuntimeError):
        report = {"blockers": ["cutover_permit_unavailable"]}
    print(json.dumps(report, sort_keys=True))
    return int("blockers" in report)


if __name__ == "__main__":
    raise SystemExit(main())
