"""Publish isolated managed account validation and quota rechecks."""
from contextlib import ExitStack, contextmanager
import time

from cgimg.http_account_proof import Proof
from cgimg.http_accounts import account_aliases
from cgimg.http_managed_lease import Work
from cgimg.http_managed_outcome import (
    UpstreamIssue, _apply_maintenance_proof, _apply_validation, _apply_validation_issue, _backoff, _observe,
    _validation_identity,
)
from cgimg.http_managed_schema import M, _binding_aliases, _epoch, nonblank, safe_int
from cgimg.http_sqlite_ledger import LedgerBusy, LedgerUnavailable
from cgimg.http_sqlite_maintenance_lease import (
    MaintenanceLease, _current, _other_owner, _validating, _write_account, claim_quota_recheck, read_quota_recheck,
)

@contextmanager
def _finish_write(ledger):
    # Retry only transaction entry. Other writers can take the lock between tries.
    deadline = time.monotonic() + 1
    with ExitStack() as transaction:
        while True:
            try:
                db = transaction.enter_context(ledger._transaction(write=True))
                break
            except LedgerBusy:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(0.05, remaining))
        yield db


def _delete(db, work):
    return db.execute("""
        DELETE FROM reservations WHERE account_id = ? AND lease_id = ? AND maintenance_claimed_at IS NOT NULL
    """, (work.account_id, work.lease_id)).rowcount == 1


def complete_quota_recheck(ledger, work, proof, *, worker_exited, clock=time.time):
    """Publish proof and release all identity aliases in one transaction."""
    if not isinstance(proof, Proof) or not all(nonblank(value) for value in
            (proof.user_id, proof.email, proof.workspace_id)):
        raise ValueError("Invalid SQLite quota proof identity")
    if (proof.remaining is None and (proof.reset is not None or proof.total is not None)
            or proof.remaining is not None and not safe_int(proof.remaining)
            or proof.total is not None and not safe_int(proof.total, proof.remaining)
            or proof.reset is not None and not nonblank(proof.reset)):
        raise ValueError("Invalid SQLite quota proof balance")
    _epoch(proof.reset)
    if worker_exited is not True:
        return False
    return _finish(ledger, work, proof, clock)


def fail_quota_recheck(ledger, work, *, worker_exited, issue=None, clock=time.time):
    """Record a classified issue or back off a confirmed child failure."""
    if worker_exited is not True:
        return False
    if issue is None:
        issue = UpstreamIssue("transient", "identity", "local_validation", "upstream_timeout")
    return _finish(ledger, work, issue, clock)


def _finish(ledger, work, evidence, clock):
    with _finish_write(ledger) as db:
        now = clock()
        current = _current(db, work, now)
        if current is None:
            return False
        account, _ = current
        managed = account[M]
        validating = _validating(managed)
        observation = Work(work.account_id, work.lease_id, managed["active_revision"],
                           managed["credential_revision"], "validate" if validating else "maintain",
                           managed["accepted_revision"],
                           managed["operation_id"])
        if validating:
            if isinstance(evidence, Proof):
                identity = _validation_identity(managed, evidence)
                aliases = account_aliases(identity)
                duplicate = (_other_owner(db, "aliases", aliases, work.account_id)
                             or _other_owner(db, "held_aliases", aliases, work.account_id))
                previous_aliases = _binding_aliases(account)
                _apply_validation(account, managed, observation, evidence, identity, duplicate=duplicate, now=now)
                if managed["state"] in {"ready", "quota_wait"}:
                    updated_aliases = _binding_aliases(account)
                    db.executemany("DELETE FROM aliases WHERE account_id = ? AND alias = ?",
                                   ((work.account_id, alias) for alias in previous_aliases - updated_aliases))
                    db.executemany("INSERT INTO aliases (account_id, alias) VALUES (?, ?)",
                                   ((work.account_id, alias) for alias in updated_aliases - previous_aliases))
            else:
                _apply_validation_issue(managed, observation, evidence, now=now)
        elif isinstance(evidence, Proof):
            _apply_maintenance_proof(managed, observation, evidence, now=now)
        elif evidence.kind not in {"transient", "rate_limit", "integration_error"}:
            _observe(managed, observation, evidence, now=now)
            state = "reauth_required" if evidence.kind == "auth_invalid" else "review_required"
            managed.update(state=state, next_check_at=None)
        else:
            _observe(managed, observation, evidence, managed["web_user_id"], now=now)
            managed["state"] = "quota_wait"
            _backoff(managed, evidence.delay, now=now)
        _write_account(db, work.account_id, account)
        if not _delete(db, work):
            raise LedgerUnavailable("SQLite quota recheck reservation could not be released")
    return True


def release_quota_recheck(ledger, work, *, worker_exited):
    """Discard a recheck without proof only after the worker has stopped."""
    if worker_exited is not True:
        return False
    with _finish_write(ledger) as db:
        return _delete(db, work)
