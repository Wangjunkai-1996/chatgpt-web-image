"""Versioned reservations and worker writes for managed accounts."""
from __future__ import annotations

from dataclasses import dataclass
import time
import uuid

from cgimg import http_accounts as store, http_leases as leases, http_managed_usage as usage
from cgimg.http_managed_schema import CREDENTIAL_FIELDS, L, M, _binding_aliases, _epoch, nonblank, safe_int


@dataclass
class Work:
    account_id: str
    lease_id: str
    active_revision: int
    credential_revision: int
    purpose: str
    accepted_revision: int
    operation_id: str


def _claimable(rows, row, purpose, now):
    m = row[M]
    if leases._active(row, now) or m["terminal_blocked"]:
        return False
    if _binding_aliases(row) & leases.busy_aliases(rows, now):
        return False
    if purpose == "generate":
        return (m["state"] == "ready" and m["desired_state"] == "active" and bool(m["quota_remaining"])
                and not usage.needs_quota_recheck(row, now))
    due = _epoch(m["next_check_at"]) <= now
    if purpose == "validate":
        return m["state"] in {"pending_validation", "draining"} and due
    return (m["state"] in {"ready", "quota_wait"} and due
            or m["state"] == "ready" and usage.needs_quota_recheck(row, now))


def _claim(row, purpose, duration, now):
    m = row[M]
    recheck = purpose == "maintain" and usage.needs_quota_recheck(row, now)
    expired = row.get(L)
    if expired:
        usage.settle(m, expired, "worker_interrupted", ended_at=expired["expires"])
    if recheck and m["state"] == "ready":
        # Republish older rows whose unknown debit was recorded before the dispatch guard.
        usage.require_quota_recheck(m, now)
        usage.advance(m)
    lease_id = uuid.uuid4().hex
    row[L] = {"id": lease_id, "expires": now + duration, "purpose": purpose, "possibly_submitted": False}
    if purpose == "generate":
        usage.begin(m, row[L], now)
    if purpose == "validate":
        m["state"] = "pending_validation"
    return _work(row, lease_id)


def claim_generation(account_id, duration):
    with store._locked():
        rows = store._read_all()
        try:
            _, row = store._find(rows, account_id)
        except RuntimeError:
            # Ordinary accounts use the legacy worker path.
            return None
        if M not in row:
            return None
        now = time.time()
        if not _claimable(rows, row, "generate", now):
            raise leases.LeaseBusy("Managed account is unavailable")
        work = _claim(row, "generate", duration, now)
        store._save_all(rows)
        return work


def claim_maintenance(duration=240):
    with store._locked():
        rows = store._read_all()
        now = time.time()
        managed = [row for row in rows if M in row]
        for purpose in ("validate", "maintain"):
            for row in sorted(managed, key=lambda a: _epoch(a[M]["next_check_at"])):
                if _claimable(rows, row, purpose, now):
                    work = _claim(row, purpose, duration, now)
                    store._save_all(rows)
                    return work
    return None


def _work(row, lease_id):
    m = row[M]
    lease = row.get(L)
    if (not isinstance(lease, dict) or lease.get("id") != lease_id
            or not leases._active(row, time.time())):
        raise leases.LeaseBusy("Managed lease is no longer valid")
    return Work(row[store.ID_FIELD], lease_id, m["active_revision"], m["credential_revision"],
                lease["purpose"], m["accepted_revision"], m["operation_id"])


def open_work(account_id, lease_id):
    with store._locked():
        _, row = store._find(store._read_all(), account_id)
        return _work(row, lease_id)


def _locked_work(work, *, credential=True, live=True):
    rows = store._read_all()
    _, row = store._find(rows, work.account_id)
    m, lease = row.get(M, {}), row.get(L)
    if (not isinstance(lease, dict) or lease.get("id") != work.lease_id
            or lease.get("purpose") != work.purpose
            or m.get("active_revision") != work.active_revision or m.get("terminal_blocked")
            or (live and not leases._active(row, time.time()))
            or (credential and m.get("credential_revision") != work.credential_revision)):
        raise leases.LeaseBusy("Managed lease is no longer valid")
    if work.purpose == "validate" and (
            m["accepted_revision"] != work.accepted_revision or m["operation_id"] != work.operation_id
            or m["state"] != "pending_validation"):
        raise leases.LeaseBusy("Validation operation is no longer current")
    return rows, row, m, lease


def snapshot(work):
    with store._locked():
        _, row, m, _ = _locked_work(work)
        return row, m


def can_finish(work):
    with store._locked():
        try:
            _locked_work(work, credential=False)
            return True
        except leases.LeaseBusy:
            return False


def may_have_submitted(work):
    with store._locked():
        try:
            _, _, _, lease = _locked_work(work, credential=False, live=False)
            return lease["possibly_submitted"]
        except leases.LeaseBusy:
            return False


def release(work):
    with store._locked():
        try:
            rows, row, m, _ = _locked_work(work, credential=False, live=False)
        except leases.LeaseBusy:
            return
        row.pop(L)
        if m["state"] == "draining":
            m["state"] = "pending_validation"
        store._save_all(rows)


def mark_submit(work):
    with store._locked():
        rows, _, m, lease = _locked_work(work)
        if (work.purpose != "generate" or lease["possibly_submitted"]
                or m["state"] not in {"ready", "draining"}):
            raise leases.LeaseBusy("Image submission is no longer permitted")
        lease["possibly_submitted"] = True
        store._save_all(rows)


def rotate(work, fields):
    with store._locked():
        rows, row, m, _ = _locked_work(work)
        if work.purpose == "validate" or m["state"] not in {"ready", "quota_wait", "draining"}:
            raise leases.LeaseBusy("Managed credentials cannot be refreshed")
        revision = m["credential_revision"] + 1
        if not safe_int(revision, 1):
            raise store.StoreUnavailable("Managed credential revision exhausted")
        row.update({k: fields[k] for k in CREDENTIAL_FIELDS if nonblank(fields.get(k))})
        m["credential_revision"] = revision
        store._save_all(rows)
        work.credential_revision = revision
