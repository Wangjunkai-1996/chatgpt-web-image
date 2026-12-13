"""Bounded image scheduling: separate processes, one job per ChatGPT account."""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
import json
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

from cgimg.http_accounts import account_aliases, cooldown_account, load_dispatch_pool
from cgimg.http_capacity import (AuthenticationUnavailable, CapacityError, NoAccountsConfigured,
                                 PreSubmissionRejection, RequestDeadlineExceeded,
                                 candidate_exclusion, log_admission, positive_quota_hint)
from cgimg.http_capacity_evidence import safe_capacity
from cgimg.http_image_trace import ImageResultError, RESULT_ERROR_CODES, WORKER_DEADLINE_ENV, request_id
from cgimg.http_leases import LeaseBusy, busy_aliases, claim_account, release_account
from cgimg import http_diagnostics as diag, http_managed, http_managed_usage, http_upscale_slots
from cgimg.super_resolution import SuperResolutionError, inference_threads

_processes = {}
_process_lock = threading.Lock()
_QUOTA_REJECTIONS = {"quota_zero", "quota_stale"}
_CONFIRMED_QUOTA_REJECTIONS = {"quota_zero", "quota_exhausted"}
_MAX_RESELECTION_ROUNDS = 3
_BUSY_ALTERNATIVES = {"active_worker", "alias_conflict", "generation_lease", "other_lease",
                      "maintenance_lease", "pending_generation_lease", "retained_generation_lease"}


def _quota_reselection_exhausted(rejections, capacity_error=None):
    if not rejections or rejections.keys() - _CONFIRMED_QUOTA_REJECTIONS:
        return False
    if capacity_error is None or isinstance(capacity_error, NoAccountsConfigured):
        return True
    return (isinstance(capacity_error, CapacityError)
            and capacity_error.snapshot["reason"] == "no_eligible_accounts"
            and not (_BUSY_ALTERNATIVES & capacity_error.snapshot.get("excluded_rows", {}).keys()))


def _reservation_stop_reason(exc):
    if isinstance(exc, RequestDeadlineExceeded):
        return "request_deadline"
    if isinstance(exc, NoAccountsConfigured):
        return "no_accounts_configured"
    if isinstance(exc, CapacityError):
        reason = exc.snapshot.get("reason")
        if reason in ("worker_limit", "no_eligible_accounts"):
            return reason
    return "reservation_failed"


def remaining_time(payload):
    if payload._deadline is None:
        payload._deadline = time.monotonic() + int(os.environ.get("CGIMG_TASK_TIMEOUT", "900"))
    remaining = payload._deadline - time.monotonic()
    if remaining <= 0:
        raise RequestDeadlineExceeded("Image request deadline exceeded")
    return remaining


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
        with diag.measure(work, "worker"):
            return _run_managed(work, payload, timeout, channel_args)


def _run_managed(work, payload, timeout, channel_args):
    args = [sys.executable, "-m", "cgimg.http_worker", work.account_id, work.lease_id]
    deadline = None
    if work.purpose != "generate":
        args.append("--maintenance")
    else:
        deadline = getattr(payload, "_deadline", None) or time.monotonic() + timeout
        env = {**channel_args.get("env", os.environ), WORKER_DEADLINE_ENV: str(deadline)}
        channel_args = {**channel_args, "env": env}
    failure = "worker_start_failed"
    exit_code = None
    try:
        # Registration and cancellation are ordered. Check after registration so a
        # pause racing with process creation still stops the just-started worker.
        with _process_lock:
            if deadline is not None and time.monotonic() >= deadline:
                raise RequestDeadlineExceeded("Image request deadline exceeded before worker start")
            process = subprocess.Popen(args, stdin=subprocess.PIPE, text=True,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **channel_args)
            _processes[(work.account_id, work.lease_id)] = process
        failure = "worker_failed"
        if not http_managed.can_finish(work):
            process.terminate()
        try:
            stdin = payload.model_dump_json(ensure_ascii=True) if payload else ""
            remaining = timeout if deadline is None else max(0.0, deadline - time.monotonic())
            stdout, _ = process.communicate(stdin, timeout=remaining)
            if deadline is not None:
                work.image_ipc_bytes = {"request": len(stdin), "response": len(stdout)}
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
            elif exit_code == 1 and stdout.strip() in _QUOTA_REJECTIONS:
                failure = stdout.strip()
            elif exit_code == 1:
                result_error = diag.result_error(work)
                if isinstance(result_error, ImageResultError) and result_error.reason == "result_poll_timeout":
                    raise result_error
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
            raise diag.result_error(work)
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
            work.image_outcome = failure or "success"
            try:
                settlement = {"require_unsubmitted": True} if failure in _QUOTA_REJECTIONS else {}
                work.image_lease = http_managed_usage.finish(work, failure, exit_code=exit_code, **settlement)
            except Exception:
                work.image_outcome = "settlement_failed"
                raise
            if failure in _QUOTA_REJECTIONS and work.image_lease == "released":
                raise PreSubmissionRejection(failure) from None
            if work.image_lease == "auth_rejected":
                raise PreSubmissionRejection("auth_invalid") from None
            if work.image_lease == "quota_rejected":
                raise PreSubmissionRejection("quota_exhausted") from None
        elif failure not in {"worker_timeout", "worker_interrupted"}:
            http_managed.release(work)


def run_image(account_id, payload):
    # Account credentials stay in the locked store, never in argv or stdout.
    timeout = remaining_time(payload)
    correlation = payload._sub2api_request_id
    try:
        managed_work = http_managed.claim_generation(account_id, timeout + 900)
    except LeaseBusy:
        raise PreSubmissionRejection("lease_conflict") from None
    trace = managed_work if managed_work is not None else SimpleNamespace(purpose="generate")
    trace.sub2api_request_id = correlation
    trace.image_route = "edit" if getattr(payload, "reference_images", ()) else "generate"
    trace.image_format = payload.output_format
    trace.image_upscale = ("explicit" if payload.explicit_upscale else
                           "auto" if payload.allow_ai_upscale else "disabled")
    if managed_work is not None:
        return run_managed(trace, payload, timeout)
    with diag.channel(trace) as channel_args:
        trace.image_outcome = "worker_failed"
        with diag.measure(trace, "worker"):
            result = _run_legacy(account_id, payload, timeout, trace, channel_args)
            trace.image_outcome = "success"
            return result


def _run_legacy(account_id, payload, timeout, trace, channel_args):
    timeout = remaining_time(payload)
    try:
        lease = claim_account(account_id, seconds=timeout + 900)
    except LeaseBusy:
        raise PreSubmissionRejection("lease_conflict") from None
    uncertain = False
    try:
        stdin = payload.model_dump_json(ensure_ascii=True)
        result = subprocess.run(
            [sys.executable, "-m", "cgimg.http_worker", account_id],
            input=stdin, text=True, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=remaining_time(payload),
            **{**channel_args, "env": {**channel_args.get("env", os.environ),
                                       WORKER_DEADLINE_ENV: str(payload._deadline)}},
        )
        trace.image_ipc_bytes = {"request": len(stdin), "response": len(result.stdout)}
        if result.returncode < 0:
            uncertain = True
            cooldown_account(account_id, seconds=900)
    except subprocess.TimeoutExpired:
        # The upstream may still be drawing after its local process is killed.
        uncertain = True
        trace.image_outcome = "worker_timeout"
        cooldown_account(account_id, seconds=900)
        diag.failure({}, "worker_timeout", trace)
        raise RuntimeError("image worker timed out; account temporarily cooling down") from None
    finally:
        if not uncertain:
            release_account(account_id, lease)
        trace.image_lease = "retained" if uncertain else "released"
    if result.returncode:
        reason = "worker_interrupted" if result.returncode < 0 else "worker_failed"
        trace.image_outcome = reason
        diag.failure({}, reason, trace, result.returncode)
        if result.stdout.strip() == "upscale_failed":
            trace.image_outcome = "upscale_failed"
            raise SuperResolutionError("Local AI upscaling failed")
        raise RuntimeError("image worker failed")
    data = json.loads(result.stdout)["data"]
    if not data or not isinstance(data[0].get("b64_json"), str):
        trace.image_outcome = "no_image"
        diag.failure({}, "no_image", trace, result.returncode)
        raise diag.result_error(trace)
    return data[:1]


@dataclass(eq=False)
class Reservation:
    identifier: str
    aliases: set[str]
    approved: bool = False


class Dispatcher:
    def __init__(self, max_concurrency=4, run_image=run_image, load_accounts=None, *,
                 batch_concurrency=4, admission_wait_secs=0, batch_two_canary_percent=0):
        if not 1 <= max_concurrency <= 128:
            raise ValueError("CGIMG_MAX_CONCURRENCY must be between 1 and 128")
        if type(batch_concurrency) is not int or not 1 <= batch_concurrency <= 4:
            raise ValueError("CGIMG_BATCH_CONCURRENCY must be between 1 and 4")
        if type(admission_wait_secs) is not int or not 0 <= admission_wait_secs <= 120:
            raise ValueError("CGIMG_ADMISSION_WAIT_SECS must be between 0 and 120")
        if type(batch_two_canary_percent) is not int or not 0 <= batch_two_canary_percent <= 100:
            raise ValueError("CGIMG_BATCH_TWO_CANARY_PERCENT must be between 0 and 100")
        http_upscale_slots.concurrency()
        inference_threads()
        self.max_concurrency = max_concurrency
        self.batch_concurrency = batch_concurrency
        self.batch_two_canary_percent = batch_two_canary_percent
        self.admission_wait_secs = admission_wait_secs
        self.admission_waiters = min(max_concurrency, 8) if admission_wait_secs else 0
        self._waiting_for_admission = 0
        self._active_requests = 0
        self._run = run_image
        self._load = load_accounts
        self._lock = threading.Condition()
        self._active = {}
        self._last_used = {}
        self._executor = ThreadPoolExecutor(max_workers=max_concurrency)

    @property
    def active_count(self):
        with self._lock:
            return len(self._active)

    def activity(self):
        with self._lock:
            return {
                "active_images": len(self._active),
                "active_image_requests": self._active_requests,
                "waiting_image_requests": self._waiting_for_admission,
            }

    def _reserve(self, count, rejected_aliases, timings):
        with self._lock:
            slots = min(count, self.max_concurrency - len(self._active))
            if slots <= 0:
                raise CapacityError("All image workers are busy.", reason="worker_limit",
                                    active_workers=len(self._active), max_workers=self.max_concurrency)
            counts = {}
            if self._load is None:
                pool = load_dispatch_pool()
                timings["pool_lock_wait_ms"] += pool.lock_wait_ms
                if not pool.configured:
                    raise NoAccountsConfigured()
                counts["configured_rows"] = pool.configured
                counts["pool_lock_wait_ms"] = round(pool.lock_wait_ms, 3)
                rows, candidates, excluded = pool.rows, pool.candidates, pool.excluded
            else:
                rows = candidates = self._load()
                excluded = Counter()
            now = time.time()
            accounts = sorted(candidates, key=lambda a: (not positive_quota_hint(a),
                                                           self._last_used.get(a["_cgimg_http_id"], 0)))
            used = busy_aliases(rows, now)
            for reservation in self._active.values():
                used.update(reservation.aliases)
            chosen = []
            for account in accounts:
                aliases = account_aliases(account)
                reason = candidate_exclusion(account, aliases, now, used, active=self._active, rejected=rejected_aliases)
                if reason:
                    excluded[reason] += 1
                    continue
                identifier = account["_cgimg_http_id"]
                chosen.append(Reservation(identifier, aliases))
                used.update(aliases)
                if len(chosen) == slots:
                    break
            if not chosen:
                raise CapacityError("No idle account with available quota hints.", reason="no_eligible_accounts",
                                    sampled_at=now, active_workers=len(self._active), max_workers=self.max_concurrency,
                                    candidate_rows=len(accounts), eligible_rows=0, excluded_rows=dict(excluded),
                                    positive_quota_rows=sum(positive_quota_hint(account) for account in accounts),
                                    **counts)
            # Publish reservations only after every selected row has been checked.
            for reservation in chosen:
                self._last_used[reservation.identifier] = time.monotonic()
                self._active[reservation.identifier] = reservation
            return chosen

    def _reserve_continuation(self, count, rejected_aliases, payload, timings, wait_phase, *, admission_wait=None):
        admission_deadline = None if admission_wait is None else time.monotonic() + admission_wait
        with self._lock:
            while True:
                remaining_time(payload)
                try:
                    return self._reserve(count, rejected_aliases, timings)
                except CapacityError as exc:
                    blocked_accounts = _BUSY_ALTERNATIVES & exc.snapshot.get("excluded_rows", {}).keys()
                    busy_workers = exc.snapshot["reason"] == "worker_limit"
                    remaining = remaining_time(payload)
                    if admission_deadline is not None:
                        remaining = min(remaining, admission_deadline - time.monotonic())
                        if remaining <= 0 or not (busy_workers or blocked_accounts):
                            raise
                        # Account maintenance may release a lease without a local worker notification.
                        if blocked_accounts:
                            remaining = min(remaining, 1)
                    elif not self._active or not (busy_workers or blocked_accounts):
                        raise
                    started = time.monotonic()
                    try:
                        self._lock.wait(remaining)
                    finally:
                        timings[wait_phase] += (time.monotonic() - started) * 1000

    def _reserve_initial(self, count, rejected_aliases, payload, timings, wait_phase):
        with self._lock:
            try:
                return self._reserve(count, rejected_aliases, timings)
            except CapacityError:
                if self._waiting_for_admission >= self.admission_waiters:
                    raise
                self._waiting_for_admission += 1
            try:
                return self._reserve_continuation(count, rejected_aliases, payload, timings, wait_phase,
                                                  admission_wait=self.admission_wait_secs)
            finally:
                self._waiting_for_admission -= 1

    def _execute(self, reservation, payload):
        with self._lock:
            if (self._active.get(reservation.identifier) is not reservation or not reservation.approved):
                return []
        try:
            remaining_time(payload)
            return self._run(reservation.identifier, payload)
        finally:
            with self._lock:
                self._active.pop(reservation.identifier)
                self._lock.notify_all()

    def _submit_batch(self, reservations, payload):
        futures = {}
        with self._lock:
            try:
                for reservation in reservations:
                    # Executor threads do not inherit the request's error archive context.
                    run = partial(copy_context().run, self._execute)
                    future = self._executor.submit(run, reservation, payload.model_copy(update={"n": 1}))
                    futures[future] = reservation
                    reservation.approved = True
            except Exception as exc:
                # submit() may raise after enqueuing the task. Only the wrappers
                # still holding their approved reservation can claim an account.
                for reservation in reservations[len(futures):]:
                    self._active.pop(reservation.identifier)
                self._lock.notify_all()
                return futures, exc
        return futures, None

    def _batch_cohort(self, payload):
        if payload.n != 4 or hasattr(payload, "reference_images") or payload.output_format == "gif":
            return "ineligible"
        if self.batch_concurrency == 1 and self.batch_two_canary_percent:
            if correlation := request_id(payload._sub2api_request_id):
                bucket = int.from_bytes(sha256(correlation.encode("ascii")).digest(), "big") % 100
                if bucket < self.batch_two_canary_percent:
                    return "batch_two"
        return "control"

    def generate(self, payload):
        # Copies for all initial/batch/replacement workers retain one deadline.
        # Keep a reusable caller-owned model free of this request's timing state.
        payload = payload.model_copy()
        cohort = self._batch_cohort(payload)
        batch_concurrency = 2 if cohort == "batch_two" else self.batch_concurrency
        timings = dict(initial_wait_ms=0.0, continuation_wait_ms=0.0, pool_lock_wait_ms=0.0)
        max_wave_size = 0
        data = []
        excluded_aliases = set()
        rejection_counts = Counter()
        retry_count = retry_success = retry_unavailable = 0
        initial_attempts = initial_conflicts = 0
        retry_limit = 0
        retry_rounds = 0
        stop_reason = None
        capacity = {}
        with self._lock:
            self._active_requests += 1
        try:
            remaining_time(payload)
            while len(data) < payload.n:
                limit = retry_limit or min(batch_concurrency, payload.n - len(data))
                continuing = bool(data or retry_limit)
                wait_phase = "continuation_wait_ms" if continuing else "initial_wait_ms"
                try:
                    remaining_time(payload)
                    if self.batch_concurrency == 1 and continuing:
                        reservations = self._reserve_continuation(limit, excluded_aliases, payload, timings, wait_phase)
                    else:
                        reservations = self._reserve_initial(limit, excluded_aliases, payload, timings, wait_phase)
                except Exception as exc:
                    stop_reason = _reservation_stop_reason(exc)
                    if isinstance(exc, CapacityError):
                        capacity = safe_capacity(exc.snapshot)
                    if retry_limit and isinstance(exc, (CapacityError, NoAccountsConfigured)):
                        retry_unavailable += retry_limit
                    if data:
                        return data
                    if rejection_counts["auth_invalid"] and isinstance(
                            exc, (CapacityError, NoAccountsConfigured, RequestDeadlineExceeded)):
                        raise AuthenticationUnavailable("No replacement for an unauthenticated account") from None
                    if _quota_reselection_exhausted(rejection_counts, exc):
                        raise ImageResultError("upstream_quota_exhausted") from None
                    # Propagated capacity errors have their own HTTP rejection event.
                    capacity = {}
                    raise
                futures, submit_error = self._submit_batch(reservations, payload)
                max_wave_size = max(max_wave_size, len(futures))
                other_failures = {"submit_failed"} if submit_error is not None else set()
                result_errors = set()
                upscale_error = None
                deadline_error = None
                rejected = 0
                if retry_limit:
                    retry_count += len(futures)
                    retry_unavailable += retry_limit - len(reservations)
                else:
                    initial_attempts += len(futures)
                for future in as_completed(futures):
                    try:
                        images = future.result()
                        if not images:
                            other_failures.add("worker_failed")
                        data.extend(images[:1])
                        if retry_limit and images:
                            retry_success += 1
                    except PreSubmissionRejection as exc:
                        rejected += 1
                        excluded_aliases.update(futures[future].aliases)
                        rejection_counts[exc.reason] += 1
                        if not retry_limit and exc.reason == "lease_conflict":
                            initial_conflicts += 1
                    except SuperResolutionError as exc:
                        upscale_error = exc
                    except RequestDeadlineExceeded as exc:
                        deadline_error = exc
                    except ImageResultError as exc:
                        result_errors.add(exc.reason)
                    except Exception:
                        other_failures.add("worker_failed")
                if other_failures or upscale_error is not None or deadline_error is not None or result_errors:
                    # Preserve why a partial batch stopped, independent of future completion order.
                    reasons = {reason if reason in RESULT_ERROR_CODES else "worker_failed" for reason in result_errors}
                    reasons.update(other_failures)
                    if upscale_error is not None:
                        reasons.add("upscale_failed")
                    if deadline_error is not None:
                        reasons.add("request_deadline")
                    stop_reason = reasons.pop() if len(reasons) == 1 else "mixed_worker_errors"
                    if data:
                        return data
                    if not other_failures:
                        if upscale_error is not None:
                            raise upscale_error
                        if rejection_counts["auth_invalid"]:
                            raise AuthenticationUnavailable("No time remains for account reselection")
                        if deadline_error is not None:
                            raise deadline_error
                        if len(result_errors) == 1:
                            raise ImageResultError(result_errors.pop())
                    raise RuntimeError("No image worker succeeded") from submit_error
                if rejected:
                    if retry_rounds >= _MAX_RESELECTION_ROUNDS:
                        stop_reason = "reselection_exhausted"
                        if data:
                            return data
                        if rejection_counts["auth_invalid"]:
                            raise AuthenticationUnavailable("Account authentication reselection exhausted")
                        if _quota_reselection_exhausted(rejection_counts):
                            raise ImageResultError("upstream_quota_exhausted")
                        raise CapacityError("Account eligibility changed.", reason="eligibility_changed")
                    retry_rounds += 1
                    retry_limit = rejected
                    continue
                if retry_limit and len(reservations) < retry_limit:
                    stop_reason = "replacement_shortfall"
                    return data
                retry_limit = 0
            return data
        except RequestDeadlineExceeded:
            stop_reason = stop_reason or "request_deadline"
            raise
        finally:
            with self._lock:
                self._active_requests -= 1
            admission = {name: round(value, 3) for name, value in timings.items()}
            if stop_reason:
                admission["stop_reason"] = stop_reason
            log_admission({"event": "image_request_admission", "cohort": cohort,
                           "requested_images": payload.n, "batch_concurrency": batch_concurrency,
                           "max_wave_size": max_wave_size, **admission, **capacity},
                          payload._sub2api_request_id, routine=True)
            if initial_attempts:
                event = "image_admission_reselection" if rejection_counts else "image_admission_attempts"
                log_admission({"event": event, "rejected": dict(rejection_counts),
                               "initial_attempts": initial_attempts, "initial_conflicts": initial_conflicts,
                               "pool_lock_wait_ms": admission["pool_lock_wait_ms"],
                               "retry_attempts": retry_count, "retry_successes": retry_success,
                               "retry_unavailable": retry_unavailable},
                              payload._sub2api_request_id, routine=not rejection_counts)

    def close(self):
        self._executor.shutdown(wait=True)
