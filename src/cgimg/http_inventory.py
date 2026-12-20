"""Durable version comparisons shared by the two managed receipt stores."""
import re
from uuid import uuid4

from cgimg.http_managed_schema import L, M, MAX_INT, _binding_aliases
from cgimg.http_quota_freshness import quota_checked_at

MAX_INVENTORY = (1 << 64) - 1
EPOCH = re.compile(r"[0-9a-f]{32}")
INVENTORY_FIELDS = (
    "operation_id", "accepted_revision", "desired_state", "permanent", "active_revision",
    "credential_revision", "web_user_id", "workspace_id", "plan_type", "terminal_blocked",
)
ROW_FIELDS = ("state", "observation", "checked_at", "next_check_at", "image_poll_cooldown_until")
USAGE_FIELDS = (
    "quota_mode", "image_quota_unreported", "quota_remaining", "quota_total", "quota_reset_at", "last_used_at",
)


def key(row):
    m = row.get(M) if row else None
    return (m["source_instance"], m["account_id"]) if m else None


def _inventory(m):
    state = m["state"]
    if state in {"ready", "quota_wait"}:
        state = "active"
    return state, *(m.get(field) for field in INVENTORY_FIELDS)


def _usage(m):
    return (
        *(m.get(field) for field in USAGE_FIELDS),
        m.get("successful_images_total", 0), m.get("recent_usage", []),
        m.get("cycle_success_ranges", []), bool(m.get("usage_balance_uncertain")),
        quota_checked_at(m) if (
            m.get("desired_state") == "active" and m.get("terminal_blocked") is False
            and m.get("state") in {"ready", "quota_wait"}
            and integer(m.get("active_revision"), 0, MAX_INT)
            and m.get("active_revision") == m.get("accepted_revision")
        ) else None,
    )


def changes(before, after):
    """Return inventory, receipt and quota-ledger changes for a single managed key."""
    if before is None or after is None:
        return True, True, after is not None
    if before == after:
        return False, False, False
    old, new = before[M], after[M]
    inventory = _inventory(old) != _inventory(new)
    usage = _usage(old) != _usage(new) or old.get("usage_revision", 0) != new.get("usage_revision", 0)
    receipt = (inventory or usage or any(old.get(field) != new.get(field) for field in ROW_FIELDS)
               or before.get(L) != after.get(L) or _binding_aliases(before) != _binding_aliases(after))
    return inventory, receipt, usage


def next_usage(previous, after, changed, recreated=False):
    stored = after[M].get("usage_revision", 0)
    if not integer(stored, 0, MAX_INT):
        raise ValueError("Invalid managed usage revision")
    minimum = previous + bool(changed or recreated) if previous is not None else stored
    updated = max(stored, minimum)
    if updated > MAX_INT:
        raise ValueError("Managed usage revision exhausted")
    return updated


def integer(value, low, high):
    return type(value) is int and low <= value <= high


def revision(epoch, sequence, counter):
    if (not isinstance(epoch, str) or not EPOCH.fullmatch(epoch)
            or not integer(sequence, 1, MAX_INVENTORY) or not integer(counter, 0, MAX_INT)
            or counter == MAX_INT):
        raise ValueError("Managed inventory revision unavailable")
    return f"{epoch}:{sequence}"


def validate_row(pair, counter):
    if (not isinstance(pair, (tuple, list)) or len(pair) != 2
            or not integer(pair[0], 1, counter) or not integer(pair[1], 0, MAX_INT)):
        raise ValueError("Managed receipt revision unavailable")
    return pair


def new_epoch():
    return uuid4().hex
