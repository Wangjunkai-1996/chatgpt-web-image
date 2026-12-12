"""Private admission diagnostics. Account counts describe the dispatcher's filtered rows."""
from contextlib import suppress
import json
import logging
import math
import time

from cgimg.auth import reset_at
from cgimg.http_accounts import ID_FIELD, MANAGED_FIELD, account_aliases
from cgimg.http_event_log import retain_image_event
from cgimg.http_image_trace import request_id
from cgimg.http_leases import LEASE_FIELD, _active, busy_aliases


class NoAccountsConfigured(RuntimeError):
    """There are no configured image accounts in the current pool."""


class AuthenticationUnavailable(RuntimeError):
    """Known unsubmitted authentication failures exhausted local reselection."""


class RequestDeadlineExceeded(RuntimeError):
    """The request's shared worker budget expired before another attempt."""


class PreSubmissionRejection(RuntimeError):
    """A specific image attempt was rejected before generation submission."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class CapacityError(RuntimeError):
    """Keep the internal capacity snapshot separate from the public 429."""

    def __init__(self, message, *, reason="unknown", sampled_at=None, **counts):
        super().__init__(message)
        self.snapshot = {"event": "image_admission_rejected", "reason": reason,
                         "sampled_at": time.time() if sampled_at is None else sampled_at, **counts}

    def log_rejection(self, correlation):
        entry = self.snapshot.copy()
        log_admission(entry, correlation)


def log_admission(entry, correlation, *, routine=False):
    if valid_id := request_id(correlation):
        entry["sub2api_request_id"] = valid_id
    with suppress(Exception):
        logger = logging.getLogger("uvicorn.error" if routine else __name__)
        logger.log(logging.INFO if routine else logging.WARNING, "%s", json.dumps(entry, separators=(",", ":")))
        retain_image_event(entry)


def dispatch_lease_reasons(rows, now):
    reasons = {}
    for account in rows:
        if _active(account, now):
            lease = account[LEASE_FIELD]
            purpose = lease.get("purpose") if isinstance(lease, dict) else None
            reason = "maintenance_lease" if purpose in ("validate", "maintain") else "generation_lease"
            for alias in account_aliases(account):
                if reasons.get(alias) != "maintenance_lease":
                    reasons[alias] = reason
    return reasons


def dispatch_block_reason(row, now, aliases_to_reasons):
    from cgimg.http_managed_usage import quota_block_reason

    if reason := quota_block_reason(row, now):
        return reason
    blockers = {aliases_to_reasons.get(alias) for alias in account_aliases(row)}
    for reason in ("maintenance_lease", "generation_lease"):
        if reason in blockers:
            return reason
    return None


def busy_account_reason(account, active, now):
    """Assign one exclusion per candidate, prioritizing the current local worker."""
    if account.get(ID_FIELD) in active:
        return "active_worker"
    if not _active(account, now):
        return "alias_conflict"
    lease = account.get(LEASE_FIELD)
    if isinstance(lease, dict):
        if lease.get("purpose") in ("validate", "maintain"):
            return "maintenance_lease"
        if lease.get("purpose") == "generate":
            if lease.get("possibly_submitted") is True and "usage_pending" not in lease:
                return "retained_generation_lease"
            return "pending_generation_lease"
    return "other_lease"


def candidate_exclusion(account, aliases, now, used, *, active=(), rejected=()):
    try:
        restore = reset_at.to_epoch(account.get("restore_at"), now) or 0
    except (OverflowError, OSError, ValueError):
        return "invalid_quota_hint"
    if not math.isfinite(restore):
        return "invalid_quota_hint"
    try:
        refresh_error = float(account.get("refresh_error_at") or 0)
    except (TypeError, ValueError, OverflowError):
        return "invalid_refresh_hint"
    if not math.isfinite(refresh_error):
        return "invalid_refresh_hint"
    if not account.get("access_token"):
        return "missing_token"
    if not aliases.isdisjoint(rejected):
        return "pre_submission_rejected"
    if aliases & used:
        return busy_account_reason(account, active, now)
    if restore > now:
        return "quota_cooldown"
    if refresh_error and now - refresh_error < 300:
        return "refresh_cooldown"
    return None


def eligible_account_count(pool):
    now = time.time()
    used = busy_aliases(pool.rows, now)
    count = 0
    for account in pool.candidates:
        aliases = account_aliases(account)
        if not candidate_exclusion(account, aliases, now, used):
            used.update(aliases)
            count += 1
    return count


def positive_quota_hint(account):
    managed = account.get(MANAGED_FIELD)
    quota = managed.get("quota_remaining") if isinstance(managed, dict) else account.get("last_quota")
    return type(quota) is int and quota > 0
