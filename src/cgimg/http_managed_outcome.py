"""Atomic validation, quota, and upstream observation outcomes."""
from __future__ import annotations

from dataclasses import dataclass
import random
import time
import uuid

from cgimg import http_accounts as store, http_managed_usage as usage
from cgimg.http_managed_lease import _locked_work, _require_quota_preflight
from cgimg.http_managed_schema import (L, OBSERVATION_CODES, TERMINAL_ENDPOINTS, _clear_quota, _duplicates, _epoch,
                                     _wipe, safe_int, timestamp)
from cgimg.http_quota_freshness import expired_cycle_at, quota_checked_at


def _quota(m, remaining, reset, total):
    usage.observe_quota(m, remaining, reset, total)
    m["state"] = "ready" if remaining else "quota_wait"
    now = time.time()
    checked = timestamp(now, timespec="microseconds")
    m.update(checked_at=checked, quota_checked_at=checked, quota_observation_at=checked,
             failures=0, quota_failures=0,
             quota_checked_revision=[m["active_revision"], m["credential_revision"]])
    next_check = now + random.uniform(5.5 * 3600, 6.5 * 3600)
    if not remaining:
        next_check = _zero_balance_check(now, reset)
    m["next_check_at"] = timestamp(next_check)


def _zero_balance_check(now, reset):
    scheduled_reset = _epoch(reset)
    return max(now + 60, scheduled_reset) if scheduled_reset > now else now + 3600


def _observe(m, work, issue, observed_user=None):
    checked = timestamp(timespec="microseconds")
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


def _backoff(m, delay=None):
    failures = min(m.get("failures", 0) + 1, 8)
    m["failures"] = failures
    m["next_check_at"] = timestamp(time.time() + (delay or min(60 * 2 ** (failures - 1), 3600)))


def complete_validation(work, proof):
    with store._locked():
        rows, row, m, _ = _locked_work(work)
        p = m["pending"]
        identity = {"user_id": proof.user_id, "email": proof.email, **{
            key: p[key] for key in ("access_token", "refresh_token")}}
        mismatch = (proof.email.casefold() != p["expected_email"].strip().casefold()
                    or (m["web_user_id"] and m["web_user_id"] != proof.user_id)
                    or (m["workspace_id"] and m["workspace_id"] != proof.workspace_id)
                    or _duplicates(rows, row, identity))
        if mismatch:
            issue = UpstreamIssue("identity_conflict", "identity", "local_validation", "identity_mismatch")
            _observe(m, work, issue, proof.user_id)
            m["state"] = "review_required"
        else:
            next_revision = m["credential_revision"] + 1
            if not safe_int(next_revision, 1):
                raise store.StoreUnavailable("Managed credential revision exhausted")
            _wipe(row)
            row.update(identity)
            m.update(active_revision=work.accepted_revision, credential_revision=next_revision,
                     email=proof.email, web_user_id=proof.user_id, workspace_id=proof.workspace_id,
                     plan_type="free", observation=None)
            _quota(m, proof.remaining, proof.reset, proof.total)
        m.pop("pending")
        row.pop(L)
        store._save_all(rows)


def _same_binding(m, proof):
    return (m["web_user_id"], m["workspace_id"], m["email"].casefold()) == (
        proof.user_id, proof.workspace_id, proof.email.casefold())


def complete_maintenance(work, proof):
    with store._locked():
        rows, _, m, _ = _locked_work(work)
        if m["state"] == "draining":
            return
        if not _same_binding(m, proof):
            issue = UpstreamIssue("identity_conflict", "identity", "local_validation", "identity_mismatch")
            _observe(m, work, issue, proof.user_id)
            m["state"] = "review_required"
        else:
            if m["observation"] and m["observation"]["kind"] in {"rate_limit", "transient", "integration_error"}:
                m["observation"] = None
            _quota(m, proof.remaining, proof.reset, proof.total)
        store._save_all(rows)


def complete_generation_preflight(work, proof):
    with store._locked():
        rows, _, m, lease = _locked_work(work)
        _require_quota_preflight(work, m, lease)
        if not _same_binding(m, proof):
            raise UpstreamIssue("identity_conflict", "identity", "local_validation", "identity_mismatch",
                                observed_user=proof.user_id)
        m["observation"] = None
        _quota(m, proof.remaining, proof.reset, proof.total)
        usage.set_quota_slot(m, lease, time.time())
        store._save_all(rows)


def generated(work):
    with store._locked():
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
            m["quota_remaining"] = max((m["quota_remaining"] or 0) - 1, 0)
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
    with store._locked():
        rows, row, m, lease = _locked_work(work)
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
        if (work.purpose in {"validate", "maintain"} and m["state"] != "draining"
                and issue.kind == "transient" and (issue.stage, issue.endpoint, issue.code) == (
                    "quota", "web_conversation_init", "quota_unknown")):
            _observe(m, work, issue, None if work.purpose == "validate" else m["web_user_id"])
            # Count missing-quota responses across maintenance workers. Only a
            # verified proof or a new management revision starts a fresh budget.
            failures = m["quota_failures"] = min(m.get("quota_failures", 0) + 1, 3)
            if failures < 3:
                if work.purpose == "maintain":
                    m["state"] = "quota_wait"
                    m["usage_balance_uncertain"] = True
                _backoff(m, 60 * 2 ** (failures - 1))
            else:
                m.update(state="review_required", next_check_at=None)
                m.pop("pending", None)
                row.pop(L, None)
        elif work.purpose == "validate":
            _observe(m, work, issue, issue.observed_user)
            if issue.kind in {"transient", "rate_limit", "integration_error"}:
                _backoff(m, issue.delay)
            else:
                m["state"] = "review_required"
                m.pop("pending")
                row.pop(L)
        elif (issue.kind == "official_terminal" and issue.personal and issue.endpoint in TERMINAL_ENDPOINTS
                and m["web_user_id"] and m["workspace_id"] and m["plan_type"] == "free"):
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
                _backoff(m, issue.delay)
            elif issue.kind == "auth_invalid" and m["observation"] is None:
                _observe(m, work, issue, m["web_user_id"])
        else:
            _observe(m, work, issue, issue.observed_user if issue.kind == "identity_conflict" else m["web_user_id"])
            if issue.kind == "auth_invalid":
                m.update(state="reauth_required", next_check_at=None)
            elif issue.kind in {"rate_limit", "transient", "integration_error"}:
                m["state"] = "quota_wait"
                _backoff(m, issue.delay)
            else:
                m.update(state="review_required", next_check_at=None)
        store._save_all(rows)
        issue.recorded = True
        if quota_preflight:
            work.quota_preflight_issue = issue
