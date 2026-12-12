"""Persist cooldown and trial eligibility with the generation settlement."""
from cgimg.http_managed_schema import M, _binding_aliases, _epoch, timestamp

FIELD = "image_poll_cooldown_until"
BLOCK_REASON = "image_poll_cooldown"
WINDOW_SECONDS = 6 * 3600
COOLDOWN_SECONDS = 3600


def active_until(m, now):
    until = m.get(FIELD)
    return until if _epoch(until) > now else None


def managed_trial_aliases(accounts):
    """Keep old account rows from bypassing cooldown or taking the managed trial."""
    aliases = set()
    for row in accounts:
        managed = row.get(M)
        if managed and managed["state"] != "removed" and FIELD in managed:
            aliases.update(_binding_aliases(row))
    return aliases


def record(m, event, now, *, qualifying_timeout):
    if event["outcome"] == "success":
        m.pop(FIELD, None)
        return
    if not qualifying_timeout:
        return
    event["image_poll_timeout"] = True
    if FIELD in m:
        # A failed trial starts another cooldown. A quota failure is neutral.
        m[FIELD] = timestamp(now + COOLDOWN_SECONDS, timespec="milliseconds")
        return
    for previous in reversed(m.get("recent_usage", ())):
        if previous["outcome"] == "success":
            break
        if previous.get("image_poll_timeout") is True:
            if 0 <= now - _epoch(previous["at"]) <= WINDOW_SECONDS:
                m[FIELD] = timestamp(now + COOLDOWN_SECONDS, timespec="milliseconds")
            break
