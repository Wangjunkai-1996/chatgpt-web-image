"""Freeze or authorize a stopped SQLite service on the same ledger."""
import argparse
import fcntl
import json
from pathlib import Path
import re
from uuid import uuid4

from cgimg.http_sqlite_ledger import LedgerIdentity, LedgerUnavailable, SqliteLedger
from cgimg.http_sqlite_snapshot_verify import frozen_state_sha256


class RollbackPermitError(RuntimeError):
    """A fixed operator error code for a refused rollback permit."""


def freeze_same_ledger(directory, identity, permit_path, *, expected_running_revision=None,
                       expected_draining_revision=None):
    """Freeze writes after the current instance and its inherited workers exit."""
    if expected_draining_revision is None:
        mode, revision = "running", expected_running_revision
    elif expected_running_revision is None:
        mode, revision = "draining", expected_draining_revision
    else:
        raise RollbackPermitError("ambiguous_expected_permit_revision")
    if not isinstance(revision, str) or not revision.strip():
        raise RollbackPermitError(f"invalid_expected_{mode}_revision")

    ledger = SqliteLedger.open_guarded(Path(directory).resolve(), identity, permit_path)
    gate = ledger._write_gate
    with gate.instance(require_existing=True), gate._locked(fcntl.LOCK_EX):
        old = gate._read()
        if old.get("mode") != mode or old.get("revision") != revision:
            raise RollbackPermitError(f"{mode}_permit_mismatch")
        # Check the active path again while neither instance startup nor permit changes are possible.
        with ledger._transaction():
            pass
        new = {**old, "mode": "frozen", "revision": uuid4().hex}
        gate._publish_locked(new)
    return {"revision": new["revision"], "mode": new["mode"], "ledger_id": identity.ledger_id,
            "batch_id": identity.batch_id, "schema_version": identity.version}


def authorize_same_ledger(directory, identity, permit_path, *, expected_frozen_revision, expected_state_sha256):
    """Reuse the release permit only after comparing the live path to the frozen backup digest."""
    if not isinstance(expected_state_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_state_sha256):
        raise RollbackPermitError("invalid_expected_state_digest")
    if not isinstance(expected_frozen_revision, str) or not expected_frozen_revision.strip():
        raise RollbackPermitError("invalid_expected_frozen_revision")

    ledger = SqliteLedger.open_guarded(Path(directory).resolve(), identity, permit_path)
    gate = ledger._write_gate
    with gate.instance(require_existing=True), gate._locked(fcntl.LOCK_EX):
        old = gate._read()
        if old.get("mode") != "frozen" or old.get("revision") != expected_frozen_revision:
            raise RollbackPermitError("frozen_permit_mismatch")
        if frozen_state_sha256(ledger) != expected_state_sha256:
            raise RollbackPermitError("frozen_snapshot_mismatch")
        new = {**old, "mode": "running", "revision": uuid4().hex}
        gate._publish_locked(new)
    return {"revision": new["revision"], "mode": new["mode"], "state_sha256": expected_state_sha256,
            "ledger_id": identity.ledger_id, "batch_id": identity.batch_id, "schema_version": identity.version}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Existing ledger directory selected by the permit")
    parser.add_argument("--permit-path", required=True, type=Path)
    parser.add_argument("--ledger-id", required=True)
    parser.add_argument("--batch", required=True)
    parser.add_argument("--schema-version", required=True, type=int)
    revisions = parser.add_mutually_exclusive_group(required=True)
    revisions.add_argument("--expected-running-revision", help="Freeze a stopped instance for backup")
    revisions.add_argument("--expected-draining-revision", help="Freeze a drained and stopped instance for backup")
    revisions.add_argument("--expected-frozen-revision", help="Resume using a verified frozen backup")
    parser.add_argument("--expect-state-sha256", help="Digest recorded from the frozen backup")
    args = parser.parse_args(argv)
    freezing = args.expected_frozen_revision is None
    if freezing == (args.expect_state_sha256 is not None):
        parser.error("--expect-state-sha256 is required only with --expected-frozen-revision")
    identity = LedgerIdentity(args.ledger_id, args.batch, args.schema_version)
    try:
        if freezing:
            report = freeze_same_ledger(args.directory, identity, args.permit_path,
                                        expected_running_revision=args.expected_running_revision,
                                        expected_draining_revision=args.expected_draining_revision)
        else:
            report = authorize_same_ledger(args.directory, identity, args.permit_path,
                                           expected_frozen_revision=args.expected_frozen_revision,
                                           expected_state_sha256=args.expect_state_sha256)
    except RollbackPermitError as exc:
        report = {"blockers": [str(exc)]}
    except BlockingIOError:
        report = {"blockers": ["release_instance_busy"]}
    except LedgerUnavailable:
        report = {"blockers": ["sqlite_ledger_unavailable" if freezing else "frozen_snapshot_unavailable"]}
    except (OSError, RuntimeError, ValueError):
        report = {"blockers": ["rollback_permit_unavailable"]}
    print(json.dumps(report, sort_keys=True))
    return int("blockers" in report)


if __name__ == "__main__":
    raise SystemExit(main())
