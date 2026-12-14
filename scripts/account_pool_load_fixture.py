"""Temporary managed account state shared by the offline load scenarios."""
import fcntl
import os
from uuid import UUID

from cgimg import http_accounts, http_managed
from cgimg.http_account_proof import Proof
from cgimg.http_release import STATE_ENV, ReleaseGate
from cgimg.http_sqlite_ledger import SqliteLedger, initialize_isolated


ACCOUNTS = 1140
REQUESTS = (("generations", 1), ("edits", 2), ("edits", 1), ("generations", 2))


def seed_accounts(reset):
    email = "fixture@example.test"
    http_managed.receive("fixture", 1, {
        "expected_target_instance": "fixture", "operation_id": str(UUID(int=1)),
        "managed_revision": 1, "desired_state": "active", "reason": "enroll", "permanent": False,
        "credentials": {"expected_email": email, "access_token": "access", "refresh_token": "refresh"},
    }, b"s" * 32)
    work = http_managed.claim_maintenance()
    http_managed.complete_validation(work, Proof("fixture", email, "personal", 10_000, reset, 10_000))
    template, = http_accounts._read_all()
    rows = []
    for index in range(1, ACCOUNTS + 1):
        email, identity = f"fixture-{index}@example.test", f"fixture-{index}"
        managed = {**template[http_accounts.MANAGED_FIELD], "account_id": index, "operation_id": str(UUID(int=index)),
                   "web_user_id": identity, "email": email}
        rows.append({**template, http_accounts.ID_FIELD: identity, http_accounts.MANAGED_FIELD: managed,
                     "email": email, "user_id": identity, "access_token": f"access-{index}", "refresh_token": f"refresh-{index}"})
    return rows


def fixture(directory, backend, rows):
    permit = directory / "release" / "permit.json"
    permit.parent.mkdir(mode=0o700, parents=True)
    if backend == "sqlite":
        isolated = initialize_isolated(directory / "ledger", "load")
        for row in rows:
            isolated.insert_account(row)
        ledger = SqliteLedger.open_guarded(isolated.path.parent, isolated.identity, permit)
        gate = ledger._write_gate
        state = {"version": 2, "target": gate._target}
    else:
        ledger = None
        http_accounts._save_all(rows)
        gate = ReleaseGate(permit, http_accounts._path())
        state = {"backend": "json", "ledger": str(gate.ledger)}
        os.environ[STATE_ENV] = str(permit)
    gate.lock_path.touch(mode=0o600)
    gate.instance_path.touch(mode=0o600)
    with gate._locked(fcntl.LOCK_EX):
        gate._publish_locked({**state, "mode": "running", "revision": "fixture"})
    return ledger, gate


def schedule(groups, period, multiplier, profile):
    if profile == "burst":
        # Estimated from production aggregates: 9 arrivals in 1 s, 10 in 10 s, 20 in 60 s.
        minute = [i / 10 for i in range(9)] + [3] + list(range(10, 60, 5))
        offsets = [60 * group + offset + copy * 0.04 for group in range(groups)
                   for offset in minute for copy in range(multiplier)]
        readiness = [60 * group for group in range(groups)]
    else:
        offsets = [index * period / (1000 * len(REQUESTS) * multiplier) for index in range(groups * len(REQUESTS))]
        readiness = [offsets[index] for index in range(0, len(offsets), 4 * len(REQUESTS))]
    return [(offset, *REQUESTS[index % len(REQUESTS)]) for index, offset in enumerate(offsets)] + [
        (offset, "readyz", 0) for offset in readiness]
