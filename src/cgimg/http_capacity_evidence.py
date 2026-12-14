"""Allow only aggregate capacity evidence, never individual account records."""

_COUNTS = ("active_workers", "max_workers", "configured_rows", "candidate_rows",
           "eligible_rows", "positive_quota_rows")
_EXCLUSIONS = (
    "account_not_ready", "missing_token", "image_poll_cooldown", "upstream_rate_limited",
    "quota_unknown", "quota_zero", "quota_stale", "invalid_quota_hint", "invalid_refresh_hint",
    "quota_cooldown", "refresh_cooldown", "pre_submission_rejected", "active_worker",
    "alias_conflict", "maintenance_lease", "retained_generation_lease", "pending_generation_lease",
    "other_lease",
)


def safe_capacity(snapshot):
    counts = {key: snapshot[key] for key in _COUNTS
              if type(snapshot.get(key)) is int and 0 <= snapshot[key] <= 1_000_000}
    if isinstance(excluded := snapshot.get("excluded_rows"), dict):
        counts["excluded_rows"] = {key: excluded[key] for key in _EXCLUSIONS
                                   if type(excluded.get(key)) is int and 0 < excluded[key] <= 1_000_000}
    if snapshot.get("pool_lock_stop") in ("waiter_limit", "budget_elapsed"):
        counts["pool_lock_stop"] = snapshot["pool_lock_stop"]
    return counts
