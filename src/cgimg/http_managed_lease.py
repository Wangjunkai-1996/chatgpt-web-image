"""Versioned reservations and worker writes for managed accounts."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import time
import uuid

from cgimg import http_accounts as store, http_leases as leases, http_managed_usage as usage
from cgimg.http_managed_schema import CREDENTIAL_FIELDS, L, M, _binding_aliases, _epoch, nonblank, safe_int
from cgimg.http_quota_freshness import (
    MAINTENANCE_PRIORITY, maintenance_due, quota_block_reason, quota_checked_at, stale_since,
)


@dataclass
class Work:
    account_id: str
    lease_id: str
    active_revision: int
    credential_revision: int
    purpose: str
    accepted_revision: int
    operation_id: str


def _claimable(busy, row, purpose, now):
    m = row[M]
    if leases._active(row, now) or m["terminal_blocked"]:
        return False
    if _binding_aliases(row) & busy:
        return False
    if purpose == "generate":
        return (m["state"] == "ready" and m["desired_state"] == "active" and bool(m["quota_remaining"])
                and quota_block_reason(row, now) is None)
    due = _epoch(m["next_check_at"]) <= now
    if purpose == "validate":
        return m["state"] in {"pending_validation", "draining"} and due
    return m["state"] in {"ready", "quota_wait"} and maintenance_due(row, now) <= now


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
        if not _claimable(leases.busy_aliases(rows, now), row, "generate", now):
            raise leases.LeaseBusy("Managed account is unavailable")
        work = _claim(row, "generate", duration, now)
        store._save_all(rows)
        return work


def claim_maintenance(duration=240):
    with store._locked():
        rows = store._read_all()
        now = time.time()
        busy = leases.busy_aliases(rows, now)
        candidates = []
        for row in rows:
            if M not in row:
                continue
            if _claimable(busy, row, "validate", now):
                due = _epoch(row[M]["next_check_at"] or row[M].get("validation_requested_at"))
                candidates.append((due - MAINTENANCE_PRIORITY, "validate", row))
            elif _claimable(busy, row, "maintain", now):
                due = maintenance_due(row, now)
                priority = MAINTENANCE_PRIORITY if quota_block_reason(row, now) else 0
                candidates.append((due - priority, "maintain", row))
        if candidates:
            _, purpose, row = min(candidates, key=lambda candidate: candidate[0])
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


def _require_quota_preflight(work, m, lease):
    if (work.purpose != "generate" or lease["possibly_submitted"] or m["state"] != "ready"
            or m["desired_state"] != "active" or m["quota_remaining"] != 1
            or m["accepted_revision"] != work.accepted_revision or m["operation_id"] != work.operation_id):
        raise leases.LeaseBusy("Last-image quota check is no longer current")


def last_image_identity(work):
    with store._locked():
        _, _, m, lease = _locked_work(work)
        if m["quota_remaining"] != 1:
            return None
        _require_quota_preflight(work, m, lease)
        return {"user_id": m["web_user_id"], "workspace_id": m["workspace_id"], "email": m["email"]}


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


@contextmanager
def recovery_binding(work):
    with store._locked():
        try:
            _, row, m, lease = _locked_work(work)
        except RuntimeError:
            yield None
            return
        if (work.purpose == "generate" and lease.get("possibly_submitted") is True
                and not lease.get("submit_rejected") and m["desired_state"] == "active"
                and m["state"] in {"ready", "quota_wait"} and m["active_revision"] == m["accepted_revision"]
                and m["accepted_revision"] == work.accepted_revision and m["operation_id"] == work.operation_id):
            yield row.get("access_token")
        else:
            yield None


def recovery_access_token(work):
    with recovery_binding(work) as token:
        return token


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
    from cgimg.http_capacity import PreSubmissionRejection

    with store._locked():
        rows, row, m, lease = _locked_work(work)
        if (work.purpose != "generate" or lease["possibly_submitted"]
                or m["state"] not in {"ready", "draining"}):
            raise leases.LeaseBusy("Image submission is no longer permitted")
        if m["quota_remaining"] == 0:
            raise PreSubmissionRejection("quota_zero")
        if stale_since(m, time.time()) is not None:
            raise PreSubmissionRejection("quota_stale")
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
        if quota_checked_at(m):
            # OAuth refresh preserves this verified binding and does not renew the quota timestamp.
            m["quota_checked_revision"] = [m["active_revision"], revision]
        m["credential_revision"] = revision
        store._save_all(rows)
        work.credential_revision = revision
