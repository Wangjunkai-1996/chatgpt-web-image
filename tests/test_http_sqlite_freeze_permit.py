"""Exercise offline freezing through the operator command and actual file locks."""
import json
import subprocess
import sys

import pytest

from cgimg.http_accounts import ID_FIELD
from cgimg.http_sqlite_backup import backup_ledger
from cgimg.http_sqlite_ledger import LedgerUnavailable
from cgimg.http_sqlite_snapshot_verify import frozen_state_sha256
from tests.test_http_sqlite_permit import _replace, stores  # noqa: F401


def _freeze(ledger, permit, revision):
    result = subprocess.run([sys.executable, "-m", "cgimg.http_sqlite_rollback_permit", str(ledger.path.parent),
                             "--permit-path", str(permit), "--ledger-id", ledger.identity.ledger_id,
                             "--batch", ledger.identity.batch_id, "--schema-version", str(ledger.identity.version),
                             "--expected-running-revision", revision],
                            capture_output=True, text=True, check=False, timeout=5)
    assert not result.stderr
    return result.returncode, json.loads(result.stdout)


def test_freeze_checks_current_instance_and_revision_before_allowing_backup(stores, tmp_path):
    permit, _, ledger, gate, target = stores
    _replace(permit, target, "running")
    ledger.insert_account({ID_FIELD: "existing"})
    previous = permit.read_bytes()
    assert not gate.instance_path.exists()
    status, report = _freeze(ledger, permit, "running")
    assert status == 1 and report.get("blockers")
    assert not gate.instance_path.exists()
    assert permit.read_bytes() == previous

    with gate.instance():
        assert _freeze(ledger, permit, "running") == (1, {"blockers": ["release_instance_busy"]})
    assert _freeze(ledger, permit, "stale") == (1, {"blockers": ["running_permit_mismatch"]})
    assert permit.read_bytes() == previous

    status, report = _freeze(ledger, permit, "running")
    assert status == 0 and report["mode"] == "frozen" and report["revision"] != "running"
    assert gate.snapshot()["revision"] == report["revision"]
    assert _freeze(ledger, permit, report["revision"]) == (1, {"blockers": ["running_permit_mismatch"]})
    with pytest.raises(LedgerUnavailable, match="frozen"):
        ledger.insert_account({ID_FIELD: "late"})
    backup = backup_ledger(ledger, tmp_path / "frozen-backup")
    assert backup.get_account("existing") == {ID_FIELD: "existing"}
    assert frozen_state_sha256(backup) == frozen_state_sha256(ledger)


def test_freeze_rejects_a_running_permit_pointing_to_another_ledger(stores):
    permit, _, ledger, gate, target = stores
    with gate.instance():
        pass
    _replace(permit, {**target, "ledger_id": "different-ledger"}, "running")
    previous = permit.read_bytes()
    assert _freeze(ledger, permit, "running") == (1, {"blockers": ["running_permit_mismatch"]})
    assert permit.read_bytes() == previous
