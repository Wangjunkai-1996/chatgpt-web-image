"""Private admission diagnostics. Account counts describe the dispatcher's filtered rows."""
from contextlib import suppress
import json
import logging
import time

from cgimg.http_accounts import ID_FIELD, MANAGED_FIELD
from cgimg.http_image_trace import request_id
from cgimg.http_leases import LEASE_FIELD, _active


class CapacityError(RuntimeError):
    """Keep the internal capacity snapshot separate from the public 429."""

    def __init__(self, message, *, reason="unknown", sampled_at=None, **counts):
        super().__init__(message)
        self.snapshot = {"event": "image_admission_rejected", "reason": reason,
                         "sampled_at": time.time() if sampled_at is None else sampled_at, **counts}

    def log_rejection(self, correlation):
        entry = self.snapshot.copy()
        if valid_id := request_id(correlation):
            entry["sub2api_request_id"] = valid_id
        # A broken diagnostic sink must not turn a pre-dispatch 429 into a 500.
        with suppress(Exception):
            logging.getLogger(__name__).warning("%s", json.dumps(entry, separators=(",", ":")))


def busy_account_reason(account, active, now):
    """Assign one exclusion per candidate, prioritizing the current local worker."""
    if account[ID_FIELD] in active:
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


def positive_quota_hint(account):
    managed = account.get(MANAGED_FIELD)
    quota = managed.get("quota_remaining") if isinstance(managed, dict) else account.get("last_quota")
    return type(quota) is int and quota > 0
