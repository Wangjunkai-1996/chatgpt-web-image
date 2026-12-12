"""Versioned multi-account auth store (auth.json v2).

Owns the on-disk schema ``{version, accounts: [...]}`` and the one-time migration
from the legacy single-account format (a flat dict with ``access_token`` at the
top level). Pure data I/O - selection / probe / quota logic lives in pool.py
(phase 02), not here.

Path + perms mirror the single-account store: we reuse ``tokens._config_dir()``
so the file location has ONE source of truth, and apply best-effort chmod 600.
Token values are never logged.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

from cgimg.auth import tokens

CURRENT_VERSION = 2
_corrupt_paths: set[Path] = set()

# Documented account record shape. The hint fields (last_quota, restore_at,
# probed_at) are OPTIONAL - absent on a freshly migrated / just-logged-in
# account, and filled later by the first probe (pool.py) or login.
ACCOUNT_FIELDS = (
    "user_id",        # dedup key - stable (access_token rotates on refresh)
    "email",
    "type",           # plan: free / plus / pro / team ...
    "access_token",
    "refresh_token",
    "id_token",
    "saved_at",
    "last_quota",       # hint: last-known remaining image quota
    "restore_at",       # internal bench marker: account unusable until this time
    "probed_at",        # hint: when we last probed get_user_info
    "quota_reset_at",   # display: backend image_gen refill time (informational)
    "refresh_error_at", # backoff: when a token refresh last failed (skip briefly)
)


def _auth_path() -> Path:
    """Single source of truth for the auth file location (shared with tokens)."""
    return tokens._config_dir() / "auth.json"


def _read_raw() -> Optional[dict[str, Any]]:
    """Read + parse auth.json. Return None on missing/corrupt - never raise."""
    p = _auth_path()
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        _corrupt_paths.add(p)
        return None
    if not isinstance(data, dict):
        _corrupt_paths.add(p)
        return None
    return data


def _migrate_if_legacy(raw: Optional[dict[str, Any]]) -> tuple[dict[str, Any], bool]:
    """Normalize any on-disk shape to v2. Return ``(v2_dict, changed)``.

    - Already v2 (has a truthy ``version``) -> normalized, ``changed=False``.
    - Legacy flat (``access_token`` present, no ``version``) -> wrapped as one
      account, ``changed=True``. Legacy never stored ``user_id`` -> "".
    - Missing / unknown shape -> empty v2, ``changed=False`` (do NOT clobber an
      unexpected file on a pure read; an explicit save will overwrite later).
    """
    if not isinstance(raw, dict):
        return {"version": CURRENT_VERSION, "accounts": []}, False
    if raw.get("version"):
        accounts = raw.get("accounts")
        accounts = accounts if isinstance(accounts, list) else []
        return {"version": CURRENT_VERSION, "accounts": accounts}, False
    if raw.get("access_token"):
        account = {k: v for k, v in raw.items() if k != "version"}
        account.setdefault("user_id", "")
        return {"version": CURRENT_VERSION, "accounts": [account]}, True
    return {"version": CURRENT_VERSION, "accounts": []}, False


def load_accounts() -> list[dict[str, Any]]:
    """Return the account list, upgrading a legacy file in-place exactly once."""
    raw = _read_raw()
    v2, changed = _migrate_if_legacy(raw)
    if changed:
        save_accounts(v2["accounts"])  # persist the upgraded shape
    return v2["accounts"]


def _lock_writer(fd: int) -> None:
    # Closing the descriptor releases the lock on both platforms.
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX)


def save_accounts(accounts: list[dict[str, Any]]) -> None:
    """Write the v2 file atomically (temp + os.replace), indent=2 utf-8, chmod 600.

    The temp-then-rename avoids a torn auth.json if the process dies (or, before
    the sequential-generation guard, raced) mid-write.
    """
    p = _auth_path()
    if p in _corrupt_paths and p.exists():
        raise RuntimeError("auth store is corrupt; preserve it for repair")
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = {"version": CURRENT_VERSION, "accounts": list(accounts)}
    lock_fd = os.open(p.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(lock_fd, "r+b") as lock:
        _lock_writer(lock.fileno())
        fd, name = tempfile.mkstemp(prefix=".auth-", dir=p.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                os.chmod(name, 0o600)
                json.dump(payload, handle, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, p)
            if hasattr(os, "O_DIRECTORY"):
                try:
                    directory_fd = os.open(p.parent, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
                except OSError:
                    pass
        finally:
            try:
                os.unlink(name)
            except FileNotFoundError:
                pass


def upsert_account(acc: dict[str, Any]) -> None:
    """Insert or replace an account, deduped by ``user_id``.

    When ``user_id`` is empty (legacy / pre-probe), fall back to dedup by
    ``access_token`` so a re-login before the first probe does not create a
    phantom duplicate. Existing fields are merged (keeps hint fields when a
    re-login payload omits them); ``saved_at`` is refreshed.
    """
    accounts = load_accounts()
    acc = {**acc, "saved_at": time.time()}
    uid = str(acc.get("user_id") or "").strip()
    tok = str(acc.get("access_token") or "").strip()
    for i, existing in enumerate(accounts):
        same_uid = bool(uid) and str(existing.get("user_id") or "").strip() == uid
        same_tok = (not uid) and bool(tok) and \
            str(existing.get("access_token") or "").strip() == tok
        if same_uid or same_tok:
            accounts[i] = {**existing, **acc}
            save_accounts(accounts)
            return
    accounts.append(acc)
    save_accounts(accounts)


def remove_account(selector: str) -> int:
    """Remove accounts whose ``user_id`` OR ``email`` equals ``selector``.

    Return the number removed.
    """
    sel = str(selector or "").strip()
    if not sel:
        return 0
    accounts = load_accounts()
    kept = [
        a for a in accounts
        if str(a.get("user_id") or "").strip() != sel
        and str(a.get("email") or "").strip() != sel
    ]
    removed = len(accounts) - len(kept)
    if removed:
        save_accounts(kept)
    return removed


def remove_all() -> None:
    """Clear every stored account."""
    save_accounts([])
