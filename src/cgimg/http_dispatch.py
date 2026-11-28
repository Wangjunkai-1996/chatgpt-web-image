"""Bounded image scheduling: separate processes, one job per ChatGPT account."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import subprocess
import sys
import threading
import time

from cgimg.auth import reset_at
from cgimg.http_accounts import account_aliases, cooldown_account, load_dispatch_accounts
from cgimg.http_leases import busy_aliases, claim_account, release_account


class CapacityError(RuntimeError):
    """Every execution slot or eligible account is currently unavailable."""


def run_image(account_id, payload):
    # Account credentials stay in the locked store, never in argv or stdout.
    timeout = int(os.environ.get("CGIMG_TASK_TIMEOUT", "900"))
    lease = claim_account(account_id, seconds=timeout + 900)
    uncertain = False
    try:
        result = subprocess.run(
            [sys.executable, "-m", "cgimg.http_worker", account_id],
            input=payload.model_dump_json(), text=True, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=timeout,
        )
        if result.returncode < 0:
            uncertain = True
            cooldown_account(account_id, seconds=900)
    except subprocess.TimeoutExpired:
        # The upstream may still be drawing after its local process is killed.
        uncertain = True
        cooldown_account(account_id, seconds=900)
        raise RuntimeError("image worker timed out; account temporarily cooling down") from None
    finally:
        if not uncertain:
            release_account(account_id, lease)
    if result.returncode:
        raise RuntimeError("image worker failed")
    data = json.loads(result.stdout)["data"]
    if not data or not isinstance(data[0].get("b64_json"), str):
        raise RuntimeError("image worker returned no image")
    return data[:1]


class Dispatcher:
    def __init__(self, max_concurrency=4, run_image=run_image,
                 load_accounts=load_dispatch_accounts):
        if not 1 <= max_concurrency <= 128:
            raise ValueError("CGIMG_MAX_CONCURRENCY must be between 1 and 128")
        self.max_concurrency = max_concurrency
        self._run = run_image
        self._load = load_accounts
        self._lock = threading.Lock()
        self._active = {}
        self._last_used = {}
        self._executor = ThreadPoolExecutor(max_workers=max_concurrency)

    @property
    def active_count(self):
        with self._lock:
            return len(self._active)

    def _reserve(self, count):
        with self._lock:
            slots = min(count, self.max_concurrency - len(self._active))
            if slots <= 0:
                raise CapacityError("All image workers are busy.")
            now = time.time()
            accounts = sorted(self._load(), key=lambda a: self._last_used.get(a["_cgimg_http_id"], 0))
            used = set().union(*self._active.values()) if self._active else set()
            used.update(busy_aliases(accounts, now))
            chosen = []
            for account in accounts:
                aliases = account_aliases(account)
                restore = reset_at.to_epoch(account.get("restore_at"), now) or 0
                try:
                    refresh_error = float(account.get("refresh_error_at") or 0)
                except (TypeError, ValueError):
                    continue
                if not account.get("access_token") or used & aliases or restore > now:
                    continue
                if refresh_error and now - refresh_error < 300:
                    continue
                identifier = account["_cgimg_http_id"]
                self._active[identifier] = aliases
                self._last_used[identifier] = time.monotonic()
                used.update(aliases)
                chosen.append(identifier)
                if len(chosen) == slots:
                    break
            if not chosen:
                raise CapacityError("No idle account with available quota hints.")
            return chosen

    def _execute(self, identifier, payload):
        try:
            return self._run(identifier, payload)
        finally:
            with self._lock:
                self._active.pop(identifier, None)

    def generate(self, payload):
        data = []
        while len(data) < payload.n:
            try:
                identifiers = self._reserve(payload.n - len(data))
            except CapacityError:
                if data:
                    return data
                raise
            futures = []
            try:
                for identifier in identifiers:
                    futures.append(self._executor.submit(self._execute, identifier,
                                   payload.model_copy(update={"n": 1})))
            except Exception:
                with self._lock:
                    for identifier in identifiers[len(futures):]:
                        self._active.pop(identifier, None)
                for future in futures:
                    try:
                        data.extend(future.result()[:1])
                    except Exception:
                        pass
                if data:
                    return data
                raise
            failed = False
            for future in as_completed(futures):
                try:
                    images = future.result()
                    if not images:
                        failed = True
                    data.extend(images[:1])
                except Exception:
                    failed = True
            if failed:
                # An upstream attempt may have consumed quota; never resubmit it.
                if not data:
                    raise RuntimeError("No image worker succeeded")
                return data
        return data

    def close(self):
        self._executor.shutdown(wait=True)
