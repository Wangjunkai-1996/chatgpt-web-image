"""Managed account wire schema and canonical record checks."""
from __future__ import annotations

from datetime import UTC, datetime
import re
import time

from cgimg import http_accounts as store, http_leases as leases


M = store.MANAGED_FIELD
L = leases.LEASE_FIELD
INSTANCE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
MAX_INT = 9007199254740991
STATES = {
    "pending_validation", "draining", "ready", "quota_wait", "paused",
    "reauth_required", "review_required", "removed",
}
REASONS = {
    "active": {"enroll", "reauthorize", "resume"},
    "paused": {"operator_pause", "plan_unconfirmed"},
    "removed": {"operator_remove", "plan_paid", "official_terminal", "source_deleted"},
}
RECEIPT_FIELDS = (
    "source_instance", "account_id", "accepted_revision", "operation_id", "desired_state",
    "permanent", "active_revision", "credential_revision", "terminal_blocked", "state",
    "web_user_id", "workspace_id", "plan_type", "quota_remaining", "quota_reset_at",
    "checked_at", "next_check_at", "observation",
)
CREDENTIAL_FIELDS = ("access_token", "refresh_token", "id_token")
PENDING_FIELDS = {"access_token", "refresh_token", "expected_email"}


class ProtocolError(ValueError):
    def __init__(self, status, code):
        self.status, self.code = status, code


def safe_int(value, minimum=0):
    return type(value) is int and minimum <= value <= MAX_INT


def nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def timestamp(epoch=None, *, timespec="seconds"):
    return datetime.fromtimestamp(time.time() if epoch is None else epoch, UTC).isoformat(
        timespec=timespec).replace("+00:00", "Z")


def _epoch(iso):
    return datetime.fromisoformat(iso).timestamp() if iso else 0


def _uuid(value):
    return isinstance(value, str) and bool(re.fullmatch(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", value))


def validate_command(body):
    required = {"expected_target_instance", "operation_id", "managed_revision",
                "desired_state", "reason", "permanent"}
    if (not isinstance(body, dict) or not required <= body.keys()
            or body.keys() - required - {"credentials", "expected_inventory_epoch"}):
        raise ProtocolError(422, "invalid_payload")
    target = body["expected_target_instance"]
    if (not isinstance(target, str) or not INSTANCE.fullmatch(target)
            or not _uuid(body["operation_id"]) or not safe_int(body["managed_revision"], 1)
            or type(body["permanent"]) is not bool):
        raise ProtocolError(422, "invalid_payload")
    if "expected_inventory_epoch" in body:
        epoch = body["expected_inventory_epoch"]
        if not isinstance(epoch, str) or not re.fullmatch(r"[0-9a-f]{32}", epoch):
            raise ProtocolError(422, "invalid_payload")
    state, reason = body["desired_state"], body["reason"]
    if (not isinstance(state, str) or not isinstance(reason, str)
            or reason not in REASONS.get(state, ())
            or body["permanent"] != (reason in {"official_terminal", "source_deleted"})):
        raise ProtocolError(422, "invalid_operation")
    if state == "active":
        candidate = body.get("credentials")
        if (not isinstance(candidate, dict) or candidate.keys() != PENDING_FIELDS
                or not all(nonblank(value) for value in candidate.values())):
            raise ProtocolError(422, "invalid_credentials")
    elif "credentials" in body:
        raise ProtocolError(422, "invalid_credentials")
    return body


def validate_records(accounts):
    keys, ids = set(), {}
    for row in accounts:
        dispatch_id = row.get(store.ID_FIELD)
        if isinstance(dispatch_id, str):
            ids[dispatch_id] = ids.get(dispatch_id, 0) + 1
        if M not in row:
            continue
        m = row[M]
        if not isinstance(m, dict) or not set(RECEIPT_FIELDS) <= m.keys():
            raise ValueError
        source, account = m["source_instance"], m["account_id"]
        if (not isinstance(source, str) or not INSTANCE.fullmatch(source)
                or not safe_int(account, 1) or (source, account) in keys
                or not nonblank(dispatch_id) or not _uuid(m["operation_id"])
                or not safe_int(m["accepted_revision"], 1) or not safe_int(m["active_revision"])
                or not safe_int(m["credential_revision"]) or m["active_revision"] > m["accepted_revision"]
                or type(m["permanent"]) is not bool or type(m["terminal_blocked"]) is not bool
                or m["state"] not in STATES or m["desired_state"] not in REASONS
                or not isinstance(m.get("digest"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", m["digest"])):
            raise ValueError
        if m["state"] in {"pending_validation", "draining"}:
            candidate = m.get("pending")
            if (not isinstance(candidate, dict) or candidate.keys() != PENDING_FIELDS
                    or not all(nonblank(value) for value in candidate.values())):
                raise ValueError
        elif "pending" in m:
            raise ValueError
        if m["state"] in {"ready", "quota_wait", "reauth_required"} and (
                not nonblank(row.get("access_token")) or not nonblank(row.get("refresh_token"))
                or not nonblank(m["web_user_id"]) or not nonblank(m["workspace_id"])
                or m["active_revision"] != m["accepted_revision"]):
            raise ValueError
        if (m["terminal_blocked"] or m["state"] == "removed") and (
                m["state"] != "removed" or any(field in row for field in CREDENTIAL_FIELDS)):
            raise ValueError
        for field in ("quota_reset_at", "checked_at", "next_check_at", "image_poll_cooldown_until"):
            value = m.get(field)
            if value is not None and not isinstance(value, str):
                raise ValueError
            _epoch(value)
        for field in ("web_user_id", "workspace_id", "plan_type"):
            if m[field] is not None and not nonblank(m[field]):
                raise ValueError
        if "personal_workspace" in m and type(m["personal_workspace"]) is not bool:
            raise ValueError
        if m["quota_remaining"] is not None and not safe_int(m["quota_remaining"]):
            raise ValueError
        if "quota_mode" in m and (m["quota_mode"] != "unreported" or m["quota_remaining"] is not None
                                  or m["plan_type"] != "free"):
            raise ValueError
        if "image_quota_unreported" in m and type(m["image_quota_unreported"]) is not bool:
            raise ValueError
        if m["observation"] is not None:
            o = m["observation"]
            if not isinstance(o, dict) or not set(OBSERVATION_FIELDS) >= o.keys() or not (
                _uuid(o.get("id")) and o.get("kind") in OBSERVATION_KINDS
                and o.get("stage") in OBSERVATION_STAGES and o.get("source_endpoint") in OBSERVATION_ENDPOINTS
                and o.get("code") in OBSERVATION_CODES and safe_int(o.get("managed_revision"), 1)
                and safe_int(o.get("credential_revision")) and isinstance(o.get("checked_at"), str)
                and (o.get("observed_web_user_id") is None or nonblank(o["observed_web_user_id"]))
                and (o.get("http_status") is None or safe_int(o["http_status"], 100) and o["http_status"] <= 599)
            ):
                raise ValueError
            _epoch(o["checked_at"])
        keys.add((source, account))
    if any(ids[row[store.ID_FIELD]] != 1 for row in accounts if M in row):
        raise ValueError


OBSERVATION_FIELDS = (
    "id", "kind", "stage", "source_endpoint", "observed_web_user_id",
    "http_status", "code", "managed_revision", "credential_revision", "checked_at",
)
OBSERVATION_KINDS = {"auth_invalid", "official_terminal", "workspace_issue", "plan_unconfirmed",
                     "plan_paid", "identity_conflict", "rate_limit", "transient", "integration_error"}
OBSERVATION_STAGES = {"identity", "plan", "quota", "refresh", "generate", "poll", "download"}
OBSERVATION_ENDPOINTS = {"web_me", "web_accounts", "web_conversation_init", "web_generation",
                         "web_poll", "web_download", "web_oauth_refresh", "local_validation"}
OBSERVATION_CODES = {
    "upstream_401", "token_revoked", "invalid_grant", "account_deleted", "account_deactivated",
    "payment_required", "subscription_expired", "deactivated_workspace", "plan_missing", "plan_conflict",
    "paid_plan", "identity_mismatch", "quota_unknown", "quota_exhausted", "upstream_429", "upstream_403",
    "upstream_timeout", "upstream_5xx", "invalid_client",
}
TERMINAL_ENDPOINTS = {"web_me", "web_accounts"}


def receipt(item):
    from cgimg import http_managed_usage as usage
    result = {key: item[key] for key in RECEIPT_FIELDS}
    result.update(usage.receipt(item))
    if item.get("quota_mode") == "unreported" or (
            item.get("image_quota_unreported") is True and item["quota_remaining"] is None
            and item["state"] in {"ready", "quota_wait"}):
        result["quota_mode"] = "unreported"
    if item.get("usage_balance_uncertain"):
        result["quota_uncertain"] = True
        result["quota_remaining"] = None
        result.pop("quota_mode", None)
        if result["state"] == "ready":
            result["state"] = "quota_wait"
    if result["observation"] is not None:
        result["observation"] = {key: item["observation"].get(key) for key in OBSERVATION_FIELDS}
    return result


def _wipe(row):
    for field in CREDENTIAL_FIELDS:
        row.pop(field, None)


def _clear_quota(m):
    from cgimg import http_managed_usage as usage
    usage.observe_quota(m, None, None, None)
    m.pop("quota_mode", None)
    m.pop("image_quota_unreported", None)
    m["next_check_at"] = None


def _duplicates(rows, row, identity):
    aliases = store.account_aliases(identity)
    return any(other is not row and aliases & _binding_aliases(other) for other in rows)


def _binding_aliases(row):
    aliases = store.account_aliases(row)
    m = row.get(M, {})
    for key in ("email", "web_user_id"):
        value = m.get(key)
        if value:
            aliases.add(("email:" + value.casefold()) if key == "email" else "identity:" + value)
    return aliases
