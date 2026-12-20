"""Verified personal account identity and image quota evidence."""
from __future__ import annotations

from dataclasses import dataclass
import math
import re
import time

from cgimg import http_managed as managed
from cgimg.auth import reset_at


@dataclass(frozen=True)
class Proof:
    user_id: str
    email: str
    workspace_id: str
    remaining: int | None
    reset: str | None
    total: int | None = None
    plan_type: str | None = "free"
    personal_workspace: bool = True


def validate_identity(me, expected_identity=None):
    if (not isinstance(me, dict) or not managed.nonblank(me.get("id"))
            or not managed.nonblank(me.get("email"))):
        raise managed.UpstreamIssue("identity_conflict", "identity", "web_me", "identity_mismatch")
    user_id, email = me["id"].strip(), me["email"].strip()
    if expected_identity is not None and (
            email.casefold() != expected_identity["email"].strip().casefold()
            or expected_identity.get("user_id") and user_id != expected_identity["user_id"]):
        raise managed.UpstreamIssue("identity_conflict", "identity", "local_validation", "identity_mismatch",
                                    observed_user=user_id)
    return user_id, email


def validate_account(account, expected_identity=None, *, observed_user=None):
    if expected_identity and expected_identity.get("workspace_id"):
        workspace = account.get("account_id") if isinstance(account, dict) else None
        if not managed.nonblank(workspace) or workspace.strip() != expected_identity["workspace_id"]:
            raise managed.UpstreamIssue("identity_conflict", "identity", "local_validation", "identity_mismatch",
                                        observed_user=observed_user)
    if not isinstance(account, dict):
        raise managed.UpstreamIssue("plan_unconfirmed", "plan", "web_accounts", "plan_missing")
    if account.get("is_deactivated") is True:
        raise managed.UpstreamIssue("workspace_issue", "plan", "web_accounts", "deactivated_workspace")
    if not managed.nonblank(account.get("account_id")):
        raise managed.UpstreamIssue("plan_unconfirmed", "plan", "web_accounts", "plan_conflict")
    return account["account_id"].strip()


def parse_proof(me, account, init, *, expected_identity=None):
    user_id, email = validate_identity(me, expected_identity)
    workspace_id = validate_account(account, expected_identity, observed_user=user_id)
    plan = account.get("plan_type")
    plan = plan.strip().lower() if isinstance(plan, str) else ""
    plan = plan if re.fullmatch(r"[a-z0-9_-]{1,32}", plan) else None
    personal = account.get("account_structure", "personal" if plan == "free" else None) == "personal"
    entries = init.get("limits_progress") if isinstance(init, dict) else None
    quotas = [entry for entry in entries if isinstance(entry, dict) and entry.get("feature_name") == "image_gen"] if isinstance(entries, list) else []
    remaining = quotas[0].get("remaining") if len(quotas) == 1 else None
    if not managed.safe_int(remaining):
        # Keep the existing personal Free behavior. Other accounts must at
        # least report the image-generation feature even if its balance is unknown.
        if (plan != "free" or not personal) and len(quotas) != 1:
            raise managed.UpstreamIssue("transient", "quota", "web_conversation_init", "quota_unknown")
        return Proof(user_id, email, workspace_id, None, None, plan_type=plan, personal_workspace=personal)
    now = time.time()
    reset = reset_at._parse(quotas[0].get("reset_after"), now)
    reset = managed.timestamp(reset) if reset is not None and math.isfinite(reset) and reset <= now + 7 * 86400 else None
    total = quotas[0].get("total")
    if not managed.safe_int(total, remaining):
        total = None
    return Proof(user_id, email, workspace_id, remaining, reset, total, plan, personal)
