"""Quota evidence and maintenance deadlines shared by dispatch and receipts."""
from cgimg import http_leases as leases
from cgimg.http_image_cooldown import BLOCK_REASON, active_until
from cgimg.http_managed_schema import L, M, _epoch, timestamp

LAST_IMAGE_MAX_AGE = 3600


def quota_checked_at(m):
    checked = m.get("quota_checked_at")
    if (isinstance(checked, str) and len(checked) == 27
            and m.get("quota_observation_at") == m["checked_at"]
            and m.get("quota_checked_revision") == [m["active_revision"], m["credential_revision"]]):
        try:
            _epoch(checked)
        except ValueError:
            return None
        return checked
    return None


def quota_is_unreported(m):
    return ((m.get("quota_mode") == "unreported" or m.get("image_quota_unreported") is True)
            and m.get("quota_remaining") is None
            and bool(m.get("web_user_id")) and bool(m.get("workspace_id"))
            and quota_checked_at(m) is not None and not m.get("usage_balance_uncertain"))


def active_binding(m):
    return (m["desired_state"] == "active" and not m["terminal_blocked"]
            and m["state"] in {"ready", "quota_wait"} and m["active_revision"] == m["accepted_revision"])


def needs_quota_recheck(row, now):
    if row[M].get("usage_balance_uncertain"):
        return True
    lease = row.get(L)
    return (isinstance(lease, dict) and lease.get("purpose") == "generate"
            and lease.get("possibly_submitted") and not lease.get("usage_debited")
            and not leases._active(row, now))


def require_quota_recheck(m, now):
    m["usage_balance_uncertain"] = True
    if m.get("state") == "ready":
        m.update(state="quota_wait", next_check_at=timestamp(now))


def _cycle_deadline(m):
    reset = _epoch(m["quota_reset_at"])
    return reset if _epoch(quota_checked_at(m)) < reset else None


def expired_cycle_at(m, now):
    due = _cycle_deadline(m)
    return due if due is not None and due <= now else None


def _stale_deadline(m, now):
    deadlines = []
    if reset := _cycle_deadline(m):
        deadlines.append(reset)
    if m["quota_remaining"] == 1:
        checked = _epoch(quota_checked_at(m))
        due = checked + LAST_IMAGE_MAX_AGE if checked else min(_epoch(m["checked_at"]), now)
        deadlines.append(due)
    return min(deadlines, default=None)


def stale_since(m, now):
    due = _stale_deadline(m, now)
    return due if due is not None and due <= now else None


def rate_limit_check_at(m, now):
    observation = m["observation"]
    scheduled = m["next_check_at"]
    if (observation and observation["kind"] == "rate_limit" and observation.get("http_status") == 429
            and (observation["managed_revision"], observation["credential_revision"])
            == (m["active_revision"], m["credential_revision"]) and _epoch(scheduled) > now):
        return scheduled
    return None


def quota_block_reason(row, now):
    m = row[M]
    if not active_binding(m):
        return None
    remaining = m["quota_remaining"]
    observation = m["observation"]
    if observation and observation["code"] == "upstream_429" and rate_limit_check_at(m, now):
        return "upstream_rate_limited"
    if needs_quota_recheck(row, now):
        return "quota_unknown"
    if remaining is None and not quota_is_unreported(m):
        return "quota_unknown"
    if remaining == 0:
        return "quota_zero"
    if stale_since(m, now) is not None:
        return "quota_stale"
    if m["state"] == "quota_wait" and not quota_checked_at(m):
        return "quota_unknown"
    if active_until(m, now):
        return BLOCK_REASON
    return None


def maintenance_due(row, now):
    m = row[M]
    scheduled = _epoch(m["next_check_at"])
    if rate_limit_check_at(m, now) is not None:
        return scheduled
    if m["state"] == "ready":
        if needs_quota_recheck(row, now):
            lease = row.get(L)
            return min(scheduled, lease["expires"] if lease else now)
        stale = _stale_deadline(m, now)
        if stale is not None:
            return min(stale, scheduled)
    return scheduled


def quota_recheck_priority(row, now):
    """Reconcile uncertain balances before other due quota maintenance."""
    due = maintenance_due(row, now)
    if needs_quota_recheck(row, now):
        return (1, due)
    can_dispatch = row[M]["state"] == "ready" and quota_block_reason(row, now) is None
    return (3 if can_dispatch else 2, due)
