"""Resolve one admitted worker's account from the guarded ledger."""
from dataclasses import dataclass, field
from hashlib import sha256
import time

from cgimg.http_capacity import RequestDeadlineExceeded
from cgimg.http_managed_schema import _binding_aliases
from cgimg.http_release import WriteDenied
from cgimg.http_sqlite_generation import (
    GenerationAttempt, _timestamp, record_generation_debit, record_generation_rejection, record_submit_intent,
)
from cgimg.http_sqlite_ledger import LedgerBusy, LedgerUnavailable, SqliteLedger, _decode_account
from cgimg.http_sqlite_preflight import complete_last_image_preflight, last_image_identity


SQLITE_WORKER_ERRORS = {
    "sqlite_storage_busy": LedgerBusy,
    "sqlite_storage_unavailable": LedgerUnavailable,
    "sqlite_request_deadline": RequestDeadlineExceeded,
}


@dataclass(frozen=True)
class SqliteWorkerStartup:
    ledger: SqliteLedger
    attempt: GenerationAttempt
    account: dict = field(repr=False)
    deadline: float


def _check_deadline(deadline, monotonic):
    if monotonic() >= deadline:
        raise RequestDeadlineExceeded("SQLite worker deadline expired")


def _admitted_gate(ledger):
    gate = ledger._write_gate
    if gate is None or not gate.worker_admitted():
        raise WriteDenied("SQLite worker was not admitted")
    return gate


def _read_attempt(ledger, attempt, deadline, *, clock, monotonic, allow_submitted):
    gate = _admitted_gate(ledger)
    with gate.write():
        _check_deadline(deadline, monotonic)
        with ledger._transaction() as db:
            now = _timestamp(clock())
            row = db.execute("""
                SELECT a.payload, coalesce(e.account_digest, g.account_digest), g.expires_at, g.submit_intent_at
                FROM generation_attempts AS g
                JOIN accounts AS a ON a.id = g.account_id
                JOIN reservations AS r ON (r.attempt_id, r.account_id, r.lease_id) = (g.id, g.account_id, g.lease_id)
                LEFT JOIN managed_generation_evidence AS e ON e.attempt_id = g.id
                WHERE (g.id, g.account_id, g.lease_id) = (?, ?, ?)
                  AND g.claimed_at <= ? AND g.expires_at > ? AND g.outcome IS NULL
                  AND (g.submit_intent_at IS NULL OR ?) AND g.submission_blocked = 0
                  AND coalesce(e.conflicted, 0) = 0
                  AND (g.refresh_intent_at IS NULL OR g.refresh_completed_at IS NOT NULL)
            """, (*attempt._key(), now, now, allow_submitted)).fetchone()
            if row is None or sha256(row[0].encode()).hexdigest() != row[1]:
                raise LedgerUnavailable("SQLite worker attempt is no longer current")
            payload, _, expires_at, intent = row
            account = _decode_account(payload, attempt.account_id)
            aliases = _binding_aliases(account)
            persisted = {alias for alias, in db.execute("SELECT alias FROM aliases WHERE account_id = ?",
                                                       (attempt.account_id,))}
            held = {alias for alias, in db.execute("SELECT alias FROM held_aliases WHERE account_id = ?",
                                                  (attempt.account_id,))}
            if aliases != persisted or not aliases.issubset(held):
                raise LedgerUnavailable("SQLite worker identity reservation does not match")
        if _timestamp(clock()) >= expires_at:
            raise LedgerUnavailable("SQLite worker lease expired")
        _check_deadline(deadline, monotonic)
    return account, intent


def open_sqlite_worker(directory, identity, permit_path, attempt, *, deadline,
                       clock=time.time, monotonic=time.monotonic):
    """Resolve the selected account inside the admitted process."""
    if not isinstance(attempt, GenerationAttempt):
        raise ValueError("Invalid SQLite generation attempt")
    deadline = _timestamp(deadline)
    _check_deadline(deadline, monotonic)
    ledger = SqliteLedger.open_guarded(directory, identity, permit_path)
    account, _ = _read_attempt(ledger, attempt, deadline, clock=clock, monotonic=monotonic, allow_submitted=False)
    return SqliteWorkerStartup(ledger, attempt, account, deadline)


class SqliteTransportWork:
    """Bind the transport to one admitted SQLite worker attempt."""

    purpose = "generate"

    def __init__(self, startup):
        if not isinstance(startup, SqliteWorkerStartup):
            raise ValueError("SQLite transport requires a validated worker startup")
        _admitted_gate(startup.ledger)
        self._startup = startup
        self.deadline = startup.deadline

    def bind_vendor_account(self, candidate_access_token=None):
        """Keep the one-image child isolated from the CLI and JSON HTTP pools."""
        from services.account_service import set_pool_provider

        def denied(*_args):
            raise LedgerUnavailable("SQLite worker requires its reserved account")

        def lookup(token):
            if candidate_access_token is not None:
                if token != candidate_access_token:
                    denied()
                return {"access_token": token}
            row, _ = self.account()
            if row.get("access_token") != token:
                denied()
            return row

        set_pool_provider(select=denied, text_token=denied, refresh=denied, remove=denied,
                          on_result=lambda *_: None, account_lookup=lookup)

    def account(self):
        startup = self._startup
        return _read_attempt(startup.ledger, startup.attempt, self.deadline,
                             clock=time.time, monotonic=time.monotonic, allow_submitted=True)

    def snapshot(self, access_token):
        account, intent = self.account()
        if not isinstance(access_token, str) or account.get("access_token") != access_token:
            raise LedgerUnavailable("SQLite worker transport credentials do not match")
        return intent is not None

    def begin_refresh(self, current_access_token):
        from cgimg.http_sqlite_refresh import reserve_refresh

        startup = self._startup
        _check_deadline(self.deadline, time.monotonic)
        _admitted_gate(startup.ledger)
        reserved = reserve_refresh(startup.ledger, startup.attempt, expected_access_token=current_access_token)
        if reserved is None:
            raise LedgerUnavailable("SQLite worker could not obtain credential refresh permission")
        return reserved

    def complete_refresh(self, fields, proof):
        from cgimg.http_sqlite_refresh import complete_refresh

        startup = self._startup
        _check_deadline(self.deadline, time.monotonic)
        _admitted_gate(startup.ledger)
        if not complete_refresh(startup.ledger, startup.attempt, fields, proof):
            raise LedgerUnavailable("SQLite worker could not install verified credentials")

    def reject_refresh(self, issue):
        from cgimg.http_sqlite_refresh import reject_refresh

        startup = self._startup
        _check_deadline(self.deadline, time.monotonic)
        _admitted_gate(startup.ledger)
        if not reject_refresh(startup.ledger, startup.attempt, issue):
            raise LedgerUnavailable("SQLite worker could not record credential rejection")

    def mark_submit(self, access_token):
        startup = self._startup
        _check_deadline(self.deadline, time.monotonic)
        _admitted_gate(startup.ledger)
        if (not isinstance(access_token, str)
                or not record_submit_intent(startup.ledger, startup.attempt, expected_access_token=access_token)):
            raise LedgerUnavailable("SQLite worker could not record submission intent")
        _check_deadline(self.deadline, time.monotonic)

    def last_image_identity(self):
        startup = self._startup
        return last_image_identity(startup.ledger, startup.attempt)

    def complete_preflight(self, proof):
        startup = self._startup
        if not complete_last_image_preflight(startup.ledger, startup.attempt, proof):
            raise LedgerUnavailable("SQLite worker could not complete last-image check")

    def generated(self):
        startup = self._startup
        if not record_generation_debit(startup.ledger, startup.attempt):
            raise LedgerUnavailable("SQLite worker could not record verified image use")

    def record_issue(self, issue, *, rejected_submit):
        startup = self._startup
        if hasattr(self, "quota_preflight_issue"):
            self.quota_preflight_issue = issue
        # Other incidents need a typed management or reconciliation transition.
        if rejected_submit:
            _admitted_gate(startup.ledger)
            if not record_generation_rejection(startup.ledger, startup.attempt, issue, rejected_submit=True):
                raise LedgerUnavailable("SQLite worker could not record submission rejection")
