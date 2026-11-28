"""Locked canonical account storage and an isolated worker's single-account view."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import fcntl
import hashlib
import json
import math
import os
import time
import uuid

from cgimg.auth import reset_at, store

ID_FIELD = "_cgimg_http_id"
_save_all = store.save_accounts


@contextmanager
def _locked():
    path = store._auth_path().with_suffix(".lock")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _read_all() -> list[dict]:
    # Avoid load_accounts' legacy migration invoking the worker's patched save.
    data, migrated = store._migrate_if_legacy(store._read_raw())
    accounts = data["accounts"]
    if migrated:
        _save_all(accounts)
    return accounts


def load_dispatch_accounts() -> list[dict]:
    """Return token-bearing rows, assigning durable dispatch IDs under a file lock."""
    with _locked():
        accounts = _read_all()
        ready, seen, changed = [], set(), False
        for account in accounts:
            if not isinstance(account, dict) or not str(account.get("access_token") or "").strip():
                continue
            identity = account.get(ID_FIELD)
            if not isinstance(identity, str) or not identity.strip() or identity in seen:
                account[ID_FIELD] = identity = uuid.uuid4().hex
                changed = True
            seen.add(identity)
            ready.append(account)
        if changed:
            _save_all(accounts)
        return ready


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
    with _locked():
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
    with _locked():
        _, original = _find(_read_all(), account_id)
        expected = _credentials(original)
        if not isinstance(expected[0], str) or not expected[0].strip():
            raise RuntimeError("Reserved account has no access token")

    def checked(accounts):
        index, current = _find(accounts, account_id)
        if _credentials(current) != expected:
            raise RuntimeError("Reserved account credentials changed outside its worker")
        return index, current

    def load_one():
        with _locked():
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
        with _locked():
            all_accounts = _read_all()
            index, _ = checked(all_accounts)
            all_accounts[index] = dict(accounts[-1])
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
