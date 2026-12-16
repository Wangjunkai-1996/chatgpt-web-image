"""Locked canonical account storage and an isolated worker's single-account view."""
from __future__ import annotations

import base64
from collections import Counter
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import time
import uuid

from cgimg.auth import reset_at, store
from cgimg.http_account_backend import JSON, configured_backend
from cgimg.http_account_lock_timing import (
    LOCK_OPERATIONS, defer_pool_timings, measure_pool_timing, record_lock_timing, record_pool_timing,
)
from cgimg.http_release import WriteDenied, configured_gate

ID_FIELD = "_cgimg_http_id"
MANAGED_FIELD = "_cgimg_managed"
_LOCK_TIMING_LOG_THRESHOLD_MS = 50.0


class StoreUnavailable(RuntimeError):
    """The canonical HTTP account file could not be used safely."""


class PoolLockBusy(Exception):
    """Only raised when a nonblocking dispatch lock attempt would wait."""


def _path():
    directory = os.environ.get("CGIMG_HTTP_ACCOUNT_DIR")
    return Path(directory) / "auth.json" if directory else store._auth_path()


def _require_json_backend():
    if configured_backend() != JSON:
        raise StoreUnavailable("HTTP JSON account store is disabled")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


@contextmanager
def _locked(*, blocking=True, operation=None):
    _require_json_backend()
    timing_operation = operation or "account_file"
    path = _path().with_suffix(".lock")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    with defer_pool_timings(), os.fdopen(fd, "a") as handle:
        started = time.monotonic_ns()
        try:
            fcntl.flock(handle, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            busy = not blocking and isinstance(exc, BlockingIOError)
            record_pool_timing(timing_operation, "lock_wait", (time.monotonic_ns() - started) / 1_000_000,
                               "busy" if busy else "error")
            if busy:
                raise PoolLockBusy from None
            raise
        acquired = time.monotonic_ns()
        wait_ms = (acquired - started) / 1_000_000
        try:
            yield wait_ms
        finally:
            hold_ms = (time.monotonic_ns() - acquired) / 1_000_000
            slow = operation in LOCK_OPERATIONS and max(wait_ms, hold_ms) >= _LOCK_TIMING_LOG_THRESHOLD_MS
            released_at = time.time() if slow else None
            released = False
            try:
                fcntl.flock(handle, fcntl.LOCK_UN)
                released = True
            finally:
                record_pool_timing(timing_operation, "lock_wait", wait_ms)
                record_pool_timing(timing_operation, "lock_hold", hold_ms, "ok" if released else "error")
            if slow:
                with suppress(Exception):
                    record_lock_timing(operation, wait_ms, hold_ms, released_at)


def _read_all(*, migrate=True, missing_ok=True) -> list[dict]:
    return _read_snapshot(migrate=migrate, missing_ok=missing_ok)[0]


def _read_snapshot(*, migrate=False, missing_ok=True):
    from cgimg.http_inventory_json import FIELD

    _require_json_backend()
    path = _path()
    try:
        with path.open(encoding="utf-8") as handle:
            raw = json.load(handle, object_pairs_hook=_unique_object)
        if not isinstance(raw, dict):
            raise ValueError
        if "version" not in raw and isinstance(raw.get("access_token"), str) and raw["access_token"]:
            accounts = store._migrate_if_legacy(raw)[0]["accounts"]
            if migrate:
                _save_all(accounts)
            return accounts, None
        if type(raw.get("version")) is not int or raw["version"] != store.CURRENT_VERSION:
            raise ValueError
        accounts = raw["accounts"]
        if not isinstance(accounts, list) or any(not isinstance(row, dict) for row in accounts):
            raise ValueError
        if any(MANAGED_FIELD in row for row in accounts):
            from cgimg.http_managed import validate_records
            validate_records(accounts)
        return accounts, raw.get(FIELD)
    except FileNotFoundError:
        if missing_ok and configured_gate(path) is None:
            return [], None
        raise StoreUnavailable("HTTP account store unavailable") from None
    except (ValueError, OSError, KeyError, TypeError, RecursionError):
        raise StoreUnavailable("HTTP account store unavailable") from None


def _save_all(accounts: list[dict], *, rotate_epoch=False):
    from cgimg import http_inventory_json as inventory
    _require_json_backend()
    path = _path()
    gate = configured_gate(path)
    try:
        with gate.write() if gate else nullcontext():
            before, metadata = _read_snapshot()
            if rotate_epoch or (metadata is None and not any(MANAGED_FIELD in row for row in before)):
                metadata = inventory.fresh()
                before = []
            else:
                inventory.validate(metadata, before)
            inventory.advance(metadata, before, accounts)
            _replace_accounts(path, accounts, metadata)
            return metadata
    except (ValueError, WriteDenied):
        raise StoreUnavailable("HTTP account store unavailable") from None


def rotate_inventory_epoch():
    """Create a new revision domain after a stopped-service restore or legacy upgrade."""
    from cgimg import http_inventory_json as inventory

    gate = configured_gate(_path())
    with (gate.instance(require_existing=True) if gate else nullcontext()), _locked():
        if gate:
            with gate._locked(fcntl.LOCK_EX):
                if gate._read().get("mode") not in {"draining", "frozen"}:
                    raise StoreUnavailable("Stop and drain the HTTP service before rotating inventory")
                rows, _ = _read_snapshot()
                metadata = inventory.fresh()
                inventory.advance(metadata, [], rows)
                _replace_accounts(_path(), rows, metadata)
        else:
            rows, _ = _read_snapshot()
            metadata = inventory.fresh()
            inventory.advance(metadata, [], rows)
            _replace_accounts(_path(), rows, metadata)


@measure_pool_timing("json_save")
def _replace_accounts(path, accounts, inventory_metadata):
    from cgimg.http_inventory_json import FIELD
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".auth-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            payload = {"version": store.CURRENT_VERSION, "accounts": accounts, FIELD: inventory_metadata}
            handle.write(json.dumps(payload, separators=(",", ":")))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        Path(name).unlink(missing_ok=True)


@dataclass
class DispatchPool:
    rows: list[dict]
    candidates: list[dict]
    configured: int
    excluded: Counter
    lock_wait_ms: float


def load_dispatch_pool(*, assign_ids=True, blocking=True):
    """Read configured and eligible accounts from the same local snapshot."""
    from cgimg.http_image_cooldown import BLOCK_REASON, managed_trial_aliases
    from cgimg.http_managed_usage import quota_block_reason

    operation = "select_pool" if assign_ids else "ready_pool"
    # The read-only probe can use the atomic file snapshot without touching the lock file.
    with (
        measure_pool_timing(operation, busy_error=PoolLockBusy),
        (_locked(blocking=blocking, operation=operation) if assign_ids else nullcontext(0.0)) as lock_wait_ms,
    ):
        accounts = _read_all(migrate=False)
        now = time.time()
        trial_aliases = managed_trial_aliases(accounts)
        ready, seen, excluded = [], set(), Counter()
        configured, changed = 0, False
        for account in accounts:
            token = str(account.get("access_token") or "").strip()
            managed = account.get(MANAGED_FIELD)
            if managed:
                if managed["state"] == "removed":
                    continue
                configured += 1
                reason = quota_block_reason(account, now)
                if reason or managed["state"] != "ready" or managed["desired_state"] != "active":
                    excluded[reason or "account_not_ready"] += 1
                    continue
            elif token:
                configured += 1
                if trial_aliases and account_aliases(account) & trial_aliases:
                    excluded[BLOCK_REASON] += 1
                    continue
            if not token:
                excluded["missing_token"] += 1
                continue
            identity = account.get(ID_FIELD)
            if assign_ids and (not isinstance(identity, str) or not identity.strip() or identity in seen):
                account[ID_FIELD] = identity = uuid.uuid4().hex
                changed = True
            if isinstance(identity, str):
                seen.add(identity)
            ready.append(account)
        if changed:
            _save_all(accounts)
        return DispatchPool(accounts, ready, configured, excluded, lock_wait_ms)


def load_dispatch_accounts() -> list[dict]:
    return load_dispatch_pool().candidates


def read_dispatch_pool():
    return load_dispatch_pool(assign_ids=False)


def _claims(token: str) -> dict:
    try:
        part = token.split(".")[1]
        decoded = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return decoded if isinstance(decoded, dict) else {}
    except (ValueError, IndexError, UnicodeDecodeError):
        return {}


def account_aliases(account: dict) -> set[str]:
    """Known identity aliases for conservative deduplication, never authentication."""
    aliases = set()
    dispatch_id = account.get(ID_FIELD)
    if isinstance(dispatch_id, str) and dispatch_id:
        aliases.add("id:" + dispatch_id)
    identity = str(account.get("user_id") or "").strip()
    if identity:
        aliases.add("identity:" + identity)
    email = str(account.get("email") or "").strip().casefold()
    if email:
        aliases.add("email:" + email)
    for field in ("access_token", "refresh_token", "id_token"):
        token = str(account.get(field) or "").strip()
        if not token:
            continue
        aliases.add("token:" + hashlib.sha256(token.encode()).hexdigest())
        claims = _claims(token)
        auth = claims.get("https://api.openai.com/auth")
        auth = auth if isinstance(auth, dict) else {}
        for value in (claims.get("sub"), claims.get("chatgpt_user_id"),
                      auth.get("chatgpt_user_id")):
            if isinstance(value, str) and value.strip():
                aliases.add("identity:" + value.strip())
    return aliases


def _find(accounts: list[dict], account_id: str) -> tuple[int, dict]:
    matches = [(i, row) for i, row in enumerate(accounts)
               if isinstance(row, dict) and row.get(ID_FIELD) == account_id]
    if len(matches) != 1:
        raise RuntimeError("Reserved account was removed or has an ambiguous identity")
    return matches[0]


def _credentials(account: dict) -> tuple:
    return tuple(account.get(field) for field in ("access_token", "refresh_token", "id_token"))


def cooldown_account(account_id: str, seconds: int = 900) -> None:
    """Bench an uncertain timed-out account without shortening an existing cooldown."""
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("Account cooldown must be a positive finite duration")
    with _locked(operation="cooldown_account"):
        accounts = _read_all()
        _, account = _find(accounts, account_id)
        now = time.time()
        # Preserve even long existing deadlines; to_epoch intentionally clamps them.
        existing = reset_at._parse(account.get("restore_at"), now) or 0
        existing = existing if math.isfinite(existing) else 0
        account["restore_at"] = reset_at.to_iso(max(existing, now + seconds))
        _save_all(accounts)


def bind_account(account_id: str) -> None:
    """Worker-only: expose one row and persist every refresh immediately to auth.json.

    The HTTP parent reserves the account for this process. CLI account changes
    require stopping the service; unexpected deletion/token replacement fails closed.
    """
    with _locked(operation="bind_legacy_account"):
        _, original = _find(_read_all(), account_id)
        if MANAGED_FIELD in original:
            raise RuntimeError("Managed accounts require a versioned lease")
        expected = _credentials(original)
        if not isinstance(expected[0], str) or not expected[0].strip():
            raise RuntimeError("Reserved account has no access token")

    def checked(accounts):
        index, current = _find(accounts, account_id)
        if _credentials(current) != expected:
            raise RuntimeError("Reserved account credentials changed outside its worker")
        return index, current

    def load_one():
        with _locked(operation="read_legacy_account"):
            _, current = checked(_read_all())
            return [current]

    def save_one(accounts):
        nonlocal expected
        # Native upsert appends on token rotation if user_id is not known yet.
        # Its old/new pair must still refer to exactly the same reserved row.
        if (len(accounts) not in (1, 2)
                or any(not isinstance(a, dict) or a.get(ID_FIELD) != account_id for a in accounts)
                or (len(accounts) == 2 and _credentials(accounts[0]) != expected)
                or not isinstance(accounts[-1].get("access_token"), str)
                or not accounts[-1]["access_token"].strip()):
            raise RuntimeError("Worker may only update its reserved account")
        with _locked(operation="save_legacy_account"):
            all_accounts = _read_all()
            index, _ = checked(all_accounts)
            preserved = all_accounts[index]
            fields = {*store.ACCOUNT_FIELDS, "fingerprint"}
            preserved.update({key: value for key, value in accounts[-1].items() if key in fields})
            _save_all(all_accounts)
            expected = _credentials(accounts[-1])

    store.load_accounts = load_one
    store.save_accounts = save_one


def seed_pool_hint() -> bool:
    """Reuse a recent positive quota hint without another upstream probe."""
    from cgimg.auth.tokens import _jwt_exp
    from cgimg.engine.account_wiring import get_pool

    pool = get_pool()
    if len(pool._accounts) != 1:
        return False
    account = pool._accounts[0]
    now = time.time()
    try:
        age = now - float(account.get("probed_at") or 0)
        quota = account.get("last_quota")
        token = str(account.get("access_token") or "")
        usable = (0 <= age <= 300 and isinstance(quota, (int, float))
                  and not isinstance(quota, bool) and quota > 0
                  and pool._hint_alive(account) and _jwt_exp(token) > now + 120)
    except (TypeError, ValueError):
        return False
    if usable:
        pool._active_token = token
    return bool(usable)
