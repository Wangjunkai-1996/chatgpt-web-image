"""Bounded image scheduling: separate processes, one job per ChatGPT account."""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import subprocess
import sys
import threading
import time

from cgimg.auth import reset_at
from cgimg.http_accounts import account_aliases, cooldown_account, load_dispatch_accounts
from cgimg.http_capacity import CapacityError, busy_account_reason, positive_quota_hint
from cgimg.http_leases import busy_aliases, claim_account, release_account
from cgimg import http_diagnostics as diag, http_managed, http_managed_usage
from cgimg.super_resolution import SuperResolutionError

_processes = {}
_process_lock = threading.Lock()


def cancel_managed(account_id, lease_id):
    with _process_lock:
        process = _processes.get((account_id, lease_id))
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass


def run_managed(work, payload=None, timeout=240):
    with diag.channel(work) as channel_args:
        return _run_managed(work, payload, timeout, channel_args)


def _run_managed(work, payload, timeout, channel_args):
    args = [sys.executable, "-m", "cgimg.http_worker", work.account_id, work.lease_id]
    if work.purpose != "generate":
        args.append("--maintenance")
    failure = "worker_start_failed"
    exit_code = None
    try:
        # Registration and cancellation are ordered. Check after registration so a
        # pause racing with process creation still stops the just-started worker.
        with _process_lock:
            process = subprocess.Popen(args, stdin=subprocess.PIPE, text=True,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **channel_args)
            _processes[(work.account_id, work.lease_id)] = process
        failure = "worker_failed"
        if not http_managed.can_finish(work):
            process.terminate()
        try:
            stdout, _ = process.communicate(payload.model_dump_json() if payload else "", timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            failure = "worker_timeout"
            process.kill()
            process.communicate()
            exit_code = process.returncode
            diag.capture(work, exc, code=failure)
            raise RuntimeError("Managed worker deadline exceeded") from None
        exit_code = process.returncode
        if exit_code:
            if exit_code < 0:
                failure = "worker_interrupted"
            elif stdout.strip() == "invalid_image":
                failure = "invalid_image"
            elif stdout.strip() == "upscale_failed":
                failure = "upscale_failed"
                raise SuperResolutionError("Local AI upscaling failed")
            raise RuntimeError("Managed worker failed")
        if work.purpose != "generate":
            return None
        if not http_managed.can_finish(work):
            failure = "lease_revoked"
            raise RuntimeError("Managed worker lease was revoked")
        failure = "worker_protocol_error"
        result = json.loads(stdout)["data"]
        if not isinstance(result, list) or (result and not isinstance(result[0], dict)):
            raise ValueError("Invalid managed worker result")
        failure = "no_image"
        if not result or not isinstance(result[0].get("b64_json"), str) or not result[0]["b64_json"].strip():
            raise RuntimeError("Managed worker returned no image")
        failure = None
        return result[:1]
    except Exception as exc:
        # A child that exited with an error has already had the chance to record
        # its actual exception. A dispatcher traceback would obscure its origin.
        if not exit_code and failure != "worker_timeout":
            diag.capture(work, exc, code=failure)
        raise
    finally:
        with _process_lock:
            _processes.pop((work.account_id, work.lease_id), None)
        if work.purpose == "generate":
            http_managed_usage.finish(work, failure, exit_code=exit_code)
        elif failure not in {"worker_timeout", "worker_interrupted"}:
            http_managed.release(work)


def run_image(account_id, payload):
    # Account credentials stay in the locked store, never in argv or stdout.
    timeout = int(os.environ.get("CGIMG_TASK_TIMEOUT", "900"))
    managed_work = http_managed.claim_generation(account_id, timeout + 900)
    if managed_work is not None:
        return run_managed(managed_work, payload, timeout)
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
        if result.stdout.strip() == "upscale_failed":
            raise SuperResolutionError("Local AI upscaling failed")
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
        self._upscale_lock = threading.Lock()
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
                raise CapacityError("All image workers are busy.", reason="worker_limit",
                                    active_workers=len(self._active), max_workers=self.max_concurrency)
            now = time.time()
            accounts = sorted(self._load(), key=lambda a: self._last_used.get(a["_cgimg_http_id"], 0))
            used = set().union(*self._active.values()) if self._active else set()
            used.update(busy_aliases(accounts, now))
            chosen = []
            excluded = Counter()
            for account in accounts:
                aliases = account_aliases(account)
                restore = reset_at.to_epoch(account.get("restore_at"), now) or 0
                try:
                    refresh_error = float(account.get("refresh_error_at") or 0)
                except (TypeError, ValueError):
                    excluded["invalid_refresh_hint"] += 1
                    continue
                if not account.get("access_token"):
                    excluded["missing_token"] += 1
                    continue
                if used & aliases:
                    excluded[busy_account_reason(account, self._active, now)] += 1
                    continue
                if restore > now:
                    excluded["quota_cooldown"] += 1
                    continue
                if refresh_error and now - refresh_error < 300:
                    excluded["refresh_cooldown"] += 1
                    continue
                identifier = account["_cgimg_http_id"]
                self._active[identifier] = aliases
                self._last_used[identifier] = time.monotonic()
                used.update(aliases)
                chosen.append(identifier)
                if len(chosen) == slots:
                    break
            if not chosen:
                raise CapacityError("No idle account with available quota hints.", reason="no_eligible_accounts",
                                    sampled_at=now, active_workers=len(self._active), max_workers=self.max_concurrency,
                                    candidate_rows=len(accounts), eligible_rows=0, excluded_rows=dict(excluded),
                                    positive_quota_rows=sum(positive_quota_hint(account) for account in accounts))
            return chosen

    def _execute(self, identifier, payload):
        try:
            return self._run(identifier, payload)
        finally:
            with self._lock:
                self._active.pop(identifier, None)

    def generate(self, payload):
        if not payload.upscale:
            return self._generate(payload)
        # Multiple CPU inference processes can exceed the container's memory limit.
        if not self._upscale_lock.acquire(blocking=False):
            raise CapacityError("Local AI upscaling is busy", reason="upscale_busy", max_workers=self.max_concurrency)
        try:
            return self._generate(payload)
        finally:
            self._upscale_lock.release()

    def _generate(self, payload):
        data = []
        while len(data) < payload.n:
            try:
                identifiers = self._reserve(1 if payload.upscale else payload.n - len(data))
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
                except SuperResolutionError:
                    if not data:
                        raise
                    return data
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
