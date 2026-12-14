"""Persistent account reservations survive dispatcher restarts and worker failures."""
from __future__ import annotations

import math
import time
import uuid

from cgimg import http_accounts
from cgimg.http_account_lock_timing import measure_pool_timing

LEASE_FIELD = "_cgimg_http_lease"


class LeaseBusy(RuntimeError):
    """The requested account cannot safely be reserved."""


def _active(account: dict, now: float) -> bool:
    if LEASE_FIELD not in account:
        return False
    lease = account[LEASE_FIELD]
    # A malformed reservation does not prove the previous worker has finished.
    if not isinstance(lease, dict) or not isinstance(lease.get("id"), str) or not lease["id"]:
        return True
    expires = lease.get("expires")
    if isinstance(expires, bool) or not isinstance(expires, (int, float)):
        return True
    return not math.isfinite(expires) or expires > now


def busy_aliases(accounts: list[dict], now: float | None = None) -> set[str]:
    """Return aliases held by live leases; corrupt lease hints remain unavailable."""
    now = time.time() if now is None else now
    aliases = set()
    for account in accounts:
        if isinstance(account, dict) and _active(account, now):
            aliases.update(http_accounts.account_aliases(account))
    return aliases


@measure_pool_timing("claim_legacy_account", busy_error=LeaseBusy)
def claim_account(account_id: str, seconds: float) -> str:
    """Atomically reserve one account, excluding every known duplicate identity."""
    from cgimg.http_image_cooldown import managed_trial_aliases

    if isinstance(seconds, bool) or not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("Account lease duration must be positive and finite")
    with http_accounts._locked(operation="claim_legacy_account"):
        accounts = http_accounts._read_all()
        try:
            _, target = http_accounts._find(accounts, account_id)
        except RuntimeError:
            raise LeaseBusy("Account is missing or has an ambiguous identity") from None
        now = time.time()
        if http_accounts.MANAGED_FIELD in target:
            raise LeaseBusy("Managed accounts require a versioned reservation")
        aliases = http_accounts.account_aliases(target)
        if aliases & managed_trial_aliases(accounts):
            raise LeaseBusy("Account is reserved for managed cooldown recovery")
        if aliases & busy_aliases(accounts, now):
            raise LeaseBusy("Account already has an active reservation")
        lease_id = uuid.uuid4().hex
        target[LEASE_FIELD] = {"id": lease_id, "expires": now + seconds}
        http_accounts._save_all(accounts)
        return lease_id


def release_account(account_id: str, lease_id: str) -> None:
    """Release only the exact reservation created by this caller; never its successor."""
    if not isinstance(lease_id, str) or not lease_id:
        return
    with http_accounts._locked(operation="release_legacy_account"):
        accounts = http_accounts._read_all()
        matches = [row for row in accounts if isinstance(row, dict)
                   and row.get(http_accounts.ID_FIELD) == account_id]
        if len(matches) != 1:
            return
        target = matches[0]
        lease = target.get(LEASE_FIELD)
        if isinstance(lease, dict) and lease.get("id") == lease_id:
            del target[LEASE_FIELD]
            http_accounts._save_all(accounts)
