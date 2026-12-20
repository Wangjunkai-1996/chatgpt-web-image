"""Atomic validation, quota, and upstream observation outcomes."""
from __future__ import annotations

from dataclasses import dataclass
from math import ceil
import random
import time
import uuid

from cgimg import http_accounts as store, http_managed_usage as usage
from cgimg.http_managed_lease import _locked_work, _require_quota_preflight
from cgimg.http_managed_schema import (L, OBSERVATION_CODES, TERMINAL_ENDPOINTS, _clear_quota, _duplicates, _epoch,
                                     _wipe, safe_int, timestamp)
from cgimg.http_quota_freshness import expired_cycle_at, quota_checked_at


def _quota(m, proof, *, now=None):
    remaining, reset, total = proof.remaining, proof.reset, proof.total
    m.update(plan_type=proof.plan_type, personal_workspace=proof.personal_workspace)
    usage.observe_quota(m, remaining, reset, total, now=now)
    m["state"] = "quota_wait" if remaining == 0 else "ready"
    m.pop("quota_mode", None)
    m.pop("image_quota_unreported", None)
    if remaining is None:
        if proof.plan_type == "free" and proof.personal_workspace:
            m["quota_mode"] = "unreported"
        else:
            # Older releases can read this row and will withhold unknown quota.
            m["image_quota_unreported"] = True
    now = time.time() if now is None else now
    checked = timestamp(now, timespec="microseconds")
    m.update(checked_at=checked, quota_checked_at=checked, quota_observation_at=checked,
             failures=0, quota_failures=0,
             quota_checked_revision=[m["active_revision"], m["credential_revision"]])
    next_check = now + random.uniform(5.5 * 3600, 6.5 * 3600)
    if remaining == 0:
        next_check = _zero_balance_check(now, reset)
    m["next_check_at"] = timestamp(next_check)


def _zero_balance_check(now, reset):
    scheduled_reset = _epoch(reset)
    return max(now + 60, scheduled_reset) if scheduled_reset > now else now + 3600


def _observe(m, work, issue, observed_user=None, *, now=None):
    checked = timestamp(now, timespec="microseconds")
    if quota_checked_at(m):
        # Current observations preserve the last quota proof. Older writers only update checked_at.
        m["quota_observation_at"] = checked
    m["checked_at"] = checked
    # Unclassified transport failures still back off. Only protocol evidence
    # goes into the account observation, which older readers validate strictly.
    if (work.purpose == "generate" and issue.kind in {"transient", "integration_error"}
            and issue.code not in OBSERVATION_CODES):
        return
    revision = work.accepted_revision if work.purpose == "validate" else work.active_revision
    o = {"id": str(uuid.uuid4()), "kind": issue.kind, "stage": issue.stage, "source_endpoint": issue.endpoint,
         "observed_web_user_id": observed_user, "http_status": issue.status, "code": issue.code,
         "managed_revision": revision, "credential_revision": work.credential_revision, "checked_at": checked}
    m["observation"] = o


def _backoff(m, delay=None, *, now=None):
    failures = min(m.get("failures", 0) + 1, 8)
    m["failures"] = failures
    now = time.time() if now is None else now
    backoff = min(60 * 2 ** (failures - 1), 3600)
    m["next_check_at"] = timestamp(ceil(now + max(delay, backoff)) if delay else now + backoff)


def _validation_identity(m, proof):
    p = m["pending"]
    return {"user_id": proof.user_id, "email": proof.email,
            "access_token": p["access_token"], "refresh_token": p["refresh_token"]}


def _apply_validation_issue(m, work, issue, *, now=None):
    _observe(m, work, issue, issue.observed_user, now=now)
    if issue.kind in {"transient", "rate_limit", "integration_error"}:
        _backoff(m, issue.delay, now=now)
    else:
        m["state"] = "review_required"
        m.pop("pending")


def _apply_validation(row, m, work, proof, identity, *, duplicate, now=None):
    if (proof.email.casefold() != m["pending"]["expected_email"].strip().casefold()
            or (m["web_user_id"] and m["web_user_id"] != proof.user_id)
            or (m["workspace_id"] and m["workspace_id"] != proof.workspace_id) or duplicate):
        issue = UpstreamIssue("identity_conflict", "identity", "local_validation", "identity_mismatch")
        _apply_validation_issue(m, work, issue, now=now)
        return
    next_revision = m["credential_revision"] + 1
    if not safe_int(next_revision, 1):
        raise store.StoreUnavailable("Managed credential revision exhausted")
    _wipe(row)
    row.update(identity)
    m.update(active_revision=work.accepted_revision, credential_revision=next_revision,
             email=proof.email, web_user_id=proof.user_id, workspace_id=proof.workspace_id,
             observation=None)
    _quota(m, proof, now=now)
    m.pop("pending")


def complete_validation(work, proof):
    with store._locked(operation="complete_validation"):
        rows, row, m, _ = _locked_work(work)
        identity = _validation_identity(m, proof)
        _apply_validation(row, m, work, proof, identity, duplicate=_duplicates(rows, row, identity))
        row.pop(L)
        store._save_all(rows)


def _same_binding(m, proof):
    return (m["web_user_id"], m["workspace_id"], m["email"].casefold()) == (
        proof.user_id, proof.workspace_id, proof.email.casefold())


def _apply_maintenance_proof(m, work, proof, *, now=None):
    if not _same_binding(m, proof):
        issue = UpstreamIssue("identity_conflict", "identity", "local_validation", "identity_mismatch")
        _observe(m, work, issue, proof.user_id, now=now)
        m["state"] = "review_required"
    else:
        if m["observation"] and m["observation"]["kind"] in {"rate_limit", "transient", "integration_error"}:
            m["observation"] = None
        _quota(m, proof, now=now)


def complete_maintenance(work, proof):
    with store._locked(operation="complete_maintenance"):
        rows, _, m, _ = _locked_work(work)
        if m["state"] == "draining":
            return
        _apply_maintenance_proof(m, work, proof)
        store._save_all(rows)


def complete_generation_preflight(work, proof):
    with store._locked(operation="complete_generation_preflight"):
        rows, _, m, lease = _locked_work(work)
        _require_quota_preflight(work, m, lease)
        if not _same_binding(m, proof):
            raise UpstreamIssue("identity_conflict", "identity", "local_validation", "identity_mismatch",
                                observed_user=proof.user_id)
        m["observation"] = None
        _quota(m, proof)
        usage.set_quota_slot(m, lease, time.time())
        store._save_all(rows)


def generated(work):
    with store._locked(operation="record_generation_usage"):
        rows, _, m, lease = _locked_work(work)
        if (m["state"] in {"ready", "draining"} and not lease.get("usage_debited")
                and not lease.get("submit_rejected")):
            lease["usage_debited"] = True
            usage.advance(m)
            now = time.time()
            if expired_cycle_at(m, now) is not None:
                usage.require_quota_recheck(m, now)
                store._save_all(rows)
                return
            if m["quota_remaining"] is not None:
                m["quota_remaining"] = max(m["quota_remaining"] - 1, 0)
            if m["quota_remaining"] == 0 and m["state"] == "ready":
                m["state"] = "quota_wait"
                m["next_check_at"] = timestamp(_zero_balance_check(now, m["quota_reset_at"]))
            store._save_all(rows)


@dataclass
class UpstreamIssue(Exception):
    kind: str
    stage: str
    endpoint: str
    code: str
    status: int | None = None
    delay: int | None = None
    personal: bool = False
    recorded: bool = False
    observed_user: str | None = None


def record_issue(work, issue, *, generation_evidence=True, rejected_submit=False):
    if issue.recorded:
        return
    with store._locked(operation="record_managed_issue"):
        rows, row, m, lease = _locked_work(work)
        if issue.kind == "official_terminal" and not m.get("personal_workspace", True):
            issue.kind, issue.personal = "workspace_issue", False
        quota_preflight = hasattr(work, "quota_preflight_issue")
        if quota_preflight:
            _require_quota_preflight(work, m, lease)
            if issue.kind in {"rate_limit", "transient", "integration_error"}:
                m["usage_balance_uncertain"] = True
                usage.advance(m)
        if rejected_submit:
            expires = lease.get("expires")
            if (work.purpose == "generate" and lease["possibly_submitted"] is True
                    and lease.get("usage_pending") is True and not lease.get("usage_debited")
                    and type(expires) in (int, float) and time.time() < expires < float("inf")
                    and (issue.stage, issue.endpoint, issue.status, issue.code)
                    == ("generate", "web_generation", 429, "quota_exhausted")):
                lease["submit_rejected"] = True
                # Let the rate-limit branch below keep the actual backoff.
                m["usage_balance_uncertain"] = True
        if generation_evidence:
            usage.note_issue(row.get(L), issue)
        if m["state"] in {"reauth_required", "review_required"}:
            return
        if work.purpose == "validate":
            _apply_validation_issue(m, work, issue)
            if m["state"] == "review_required":
                row.pop(L)
        elif (issue.kind == "official_terminal" and issue.personal and issue.endpoint in TERMINAL_ENDPOINTS
                and m["web_user_id"] and m["workspace_id"] and m["plan_type"] == "free"
                and m.get("personal_workspace", True)):
            _observe(m, work, issue, m["web_user_id"])
            usage.settle(m, row.get(L), "lease_revoked", work=work)
            _wipe(row)
            _clear_quota(m)
            m.pop("pending", None)
            row.pop(L)
            m.update(terminal_blocked=True, state="removed")
        elif m["state"] == "draining":
            # The pending operation owns the next transition. A genuine personal terminal
            # result above still fences off both the active and pending credentials.
            if issue.kind == "rate_limit" and issue.status == 429:
                _observe(m, work, issue, m["web_user_id"])
                _backoff(m, _issue_delay(m, issue))
            elif issue.kind == "auth_invalid" and m["observation"] is None:
                _observe(m, work, issue, m["web_user_id"])
        else:
            _observe(m, work, issue, issue.observed_user if issue.kind == "identity_conflict" else m["web_user_id"])
            if issue.kind == "auth_invalid":
                m.update(state="reauth_required", next_check_at=None)
            elif issue.kind in {"rate_limit", "transient", "integration_error"}:
                m["state"] = "quota_wait"
                if issue.kind == "rate_limit" and issue.code == "quota_exhausted":
                    m["quota_remaining"] = 0
                    m.pop("quota_mode", None)
                    m.pop("image_quota_unreported", None)
                    m.pop("usage_balance_uncertain", None)
                _backoff(m, _issue_delay(m, issue))
            else:
                m.update(state="review_required", next_check_at=None)
        store._save_all(rows)
        issue.recorded = True
        if quota_preflight:
            work.quota_preflight_issue = issue


def _issue_delay(m, issue):
    if issue.kind == "rate_limit" and issue.code == "quota_exhausted":
        reset_delay = _epoch(m["quota_reset_at"]) - time.time()
        if issue.delay or reset_delay > 0:
            return max(issue.delay or 0, reset_delay, 60)
        return 3600
    return issue.delay
