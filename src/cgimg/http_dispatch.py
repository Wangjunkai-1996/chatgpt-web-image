"""Bounded image scheduling: separate processes, one job per ChatGPT account."""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from contextvars import copy_context
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
import json
import logging
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

from cgimg.http_account_backend import BACKEND_ENV, SQLITE_WORKER
from cgimg.http_account_lock_timing import defer_pool_timings, measure_dispatch_mutex, measure_pool_timing
from cgimg.http_accounts import PoolLockBusy, account_aliases, cooldown_account, load_dispatch_pool
from cgimg.http_capacity import (AuthenticationUnavailable, CapacityError, NoAccountsConfigured,
                                 PreSubmissionRejection, RequestDeadlineExceeded,
                                 candidate_exclusion, log_admission, positive_quota_hint)
from cgimg.http_capacity_evidence import safe_capacity
from cgimg.http_image_trace import ImageResultError, RESULT_ERROR_CODES, WORKER_DEADLINE_ENV, request_id
from cgimg.http_image_evidence import LOCAL_CODES
from cgimg.http_leases import LeaseBusy, busy_aliases, claim_account, release_account
from cgimg.http_release import worker_options
from cgimg.http_sqlite_candidates import select_generation_candidates
from cgimg.http_sqlite_generation import claim_generation, finish_generation, generation_status
from cgimg.http_sqlite_ledger import LedgerBusy, LedgerUnavailable
from cgimg.http_sqlite_recovery import close_unknown_generation
from cgimg.http_sqlite_worker import SQLITE_WORKER_ERRORS
from cgimg.http_worker_cleanup import (
    Child, PendingExit, cancel_managed, drain_pending, legacy_worker, process_lock as _process_lock,
    processes as _processes, record_settlement_failure, stop_child, unregister,
)
from cgimg import http_diagnostics as diag, http_managed, http_managed_usage, http_upscale_slots
from cgimg.super_resolution import SuperResolutionError, inference_threads

_QUOTA_REJECTIONS = {"quota_zero", "quota_stale"}
_CONFIRMED_QUOTA_REJECTIONS = {"quota_zero", "quota_exhausted"}
_MAX_RESELECTION_ROUNDS = 3
# Share one lock wait budget across initial dispatch, later waves and replacements.
_LOCK_WAIT_SECS = 0.5
_LOCK_RECHECK_SECS = 0.01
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
    if isinstance(exc, LedgerUnavailable):
        return "account_store_unavailable"
    if isinstance(exc, CapacityError):
        reason = exc.snapshot.get("reason")
        if reason in ("worker_limit", "no_eligible_accounts", "pool_lock_busy"):
            return reason
    return "reservation_failed"


def _batch_failure(*, has_images: bool, other_failures: set[str], result_errors: set[str],
                   upscale_failed: bool, deadline_exceeded: bool,
                   auth_invalid: bool) -> tuple[str, type[Exception] | None] | None:
    """Return no decision for a clean wave, or its stop reason and error class.

    A stop without an error delivers all images collected so far.
    """
    if not (other_failures or result_errors or upscale_failed or deadline_exceeded):
        return None

    # Collapse unknown reasons only for diagnostics. Distinct raw failures
    # still require the generic error when no image can be delivered.
    reasons = other_failures | {r if r in RESULT_ERROR_CODES else "worker_failed" for r in result_errors}
    if upscale_failed:
        reasons.add("upscale_failed")
    if deadline_exceeded:
        reasons.add("request_deadline")
    stop = next(iter(reasons)) if len(reasons) == 1 else "mixed_worker_errors"

    if has_images:
        return stop, None
    if other_failures:
        return stop, RuntimeError
    if upscale_failed:
        return stop, SuperResolutionError
    if auth_invalid:
        return stop, AuthenticationUnavailable
    if deadline_exceeded:
        return stop, RequestDeadlineExceeded
    if len(result_errors) == 1:
        return stop, ImageResultError
    return stop, RuntimeError


def remaining_time(payload):
    if payload._deadline is None:
        payload._deadline = time.monotonic() + int(os.environ.get("CGIMG_TASK_TIMEOUT", "900"))
    remaining = payload._deadline - time.monotonic()
    if remaining <= 0:
        raise RequestDeadlineExceeded("Image request deadline exceeded")
    return remaining


def run_managed(work, payload=None, timeout=240, *, sqlite=None):
    pending = None
    try:
        with diag.channel(work) as channel_args, diag.measure(work, "worker"):
            try:
                if sqlite is None:
                    return _run_managed(work, payload, timeout, channel_args)
                return _run_managed(work, payload, timeout, channel_args, sqlite=sqlite)
            except PendingExit as exc:
                # Save ownership before either diagnostic context can fail on exit.
                pending = exc
            except LedgerBusy as exc:
                # The gateway may replay a 429. Only a committed not_sent proves that is safe.
                if sqlite is not None and not getattr(work, "sqlite_not_sent", False):
                    raise LedgerUnavailable("SQLite generation outcome is uncertain") from exc
                raise
            finally:
                # The SQLite ledger may retain an attempt without settling it.
                # Archive worker evidence here while the diagnostic channel is open.
                outcome = getattr(work, "image_outcome", None)
                if sqlite is not None and outcome not in (None, "success"):
                    try:
                        diag.failure({}, outcome, work, getattr(work, "image_exit_code", None))
                    except Exception:
                        logging.getLogger(__name__).warning("image_worker_diagnostic_report_failed")
    except Exception:
        if pending is None:
            raise
        logging.getLogger(__name__).warning("image_worker_diagnostic_cleanup_failed")
    work.diagnostic_fd = None
    pending.start()
    raise pending


def _finish_managed(work, failure, exit_code):
    if work.purpose == "generate":
        work.image_outcome = failure or "success"
        try:
            settlement = {"require_unsubmitted": True} if failure in _QUOTA_REJECTIONS else {}
            with measure_pool_timing("managed_worker", phase="settlement"):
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
    elif failure not in {"worker_timeout", "worker_interrupted"} and (exit_code is None or exit_code >= 0):
        with measure_pool_timing("maintenance_worker", phase="settlement"):
            http_managed.release(work)


def _finish_sqlite(ledger, attempt, work, failure, exit_code):
    work.image_outcome = failure or "success"
    work.image_exit_code = exit_code
    work.image_lease = "retained"
    status = generation_status(ledger, attempt)
    if status is None or status.outcome is not None or status.closed_unknown_at is not None:
        raise LedgerUnavailable("SQLite attempt disappeared or settled before worker exit")
    if status.refresh_pending:
        if failure is None:
            raise LedgerUnavailable("SQLite image worker completed with an unresolved credential refresh")
        return
    if status.evidence_conflicted:
        if failure is None:
            raise LedgerUnavailable("SQLite image debit evidence conflicted")
        return
    if status.submit_intent_at is None:
        if failure is None:
            raise LedgerUnavailable("SQLite worker returned an image without submission intent")
        outcome = "not_sent"
    elif status.confirmed_rejection_at is not None and failure is not None:
        outcome = "rejected"
    elif failure is None or (status.confirmed_debit_at is not None and failure in LOCAL_CODES):
        outcome = "used"
    else:
        if close_unknown_generation(ledger, attempt, worker_exited=True, failure=failure, work=work):
            work.image_lease = "released"
        return
    delivered = failure is None and not status.submission_blocked
    failure_code = failure if outcome == "used" and not delivered else None
    if outcome == "used" and not delivered and failure_code is None:
        failure_code = "lease_revoked"
    with measure_pool_timing("managed_worker", phase="settlement"):
        if not finish_generation(ledger, attempt, outcome, worker_exited=True,
                                 delivered=delivered, failure_code=failure_code, work=work):
            # A revoke may commit between the status read and the terminal CAS.
            # Retry only as undelivered when a fresh snapshot confirms the revoke.
            current = generation_status(ledger, attempt) if delivered else None
            if (current is None or not current.submission_blocked or current.confirmed_debit_at is None
                    or not finish_generation(ledger, attempt, "used", worker_exited=True,
                                             delivered=False, failure_code="lease_revoked", work=work)):
                raise LedgerUnavailable("SQLite generation settlement was rejected")
            delivered = False
    work.sqlite_not_sent = outcome == "not_sent"
    if work.sqlite_not_sent and work.image_lease == "auth_rejected":
        raise PreSubmissionRejection("auth_invalid")
    work.image_lease = "quota_rejected" if outcome == "rejected" else "released"
    if failure is None and not delivered:
        work.image_outcome = "lease_revoked"
        raise RuntimeError("SQLite generation was revoked")
    if outcome == "rejected":
        raise PreSubmissionRejection("quota_exhausted")
    if outcome == "not_sent" and failure in _QUOTA_REJECTIONS:
        raise PreSubmissionRejection(failure)


def run_sqlite_generation(ledger, attempt, payload):
    trace = SimpleNamespace(purpose="generate", attempt_id=attempt.attempt_id,
                            account_id=attempt.account_id, lease_id=attempt.lease_id,
                            sub2api_request_id=payload._sub2api_request_id,
                            image_route="edit" if getattr(payload, "reference_images", ()) else "generate",
                            image_format=payload.output_format,
                            image_upscale=("explicit" if payload.explicit_upscale else
                                           "auto" if payload.allow_ai_upscale else "disabled"))
    # The request already has a deadline. Check again inside the spawn boundary
    # so expiry here still flows through confirmed no-start settlement.
    return run_managed(trace, payload, sqlite=(ledger, attempt))


def _run_managed(work, payload, timeout, channel_args, *, sqlite=None):
    args = [sys.executable, "-m", "cgimg.http_worker", work.account_id, work.lease_id]
    finish = partial(_finish_managed, work)
    if sqlite is not None:
        ledger, attempt = sqlite
        identity = ledger.identity
        args[3:] = ["--sqlite-generation", str(ledger.path.parent), identity.ledger_id, identity.batch_id,
                    str(identity.version), str(ledger._write_gate.path), *attempt._key()]
        finish = partial(_finish_sqlite, ledger, attempt, work)

    def can_finish():
        if sqlite is None:
            return http_managed.can_finish(work)
        status = generation_status(ledger, attempt)
        return (status is not None and status.outcome is None and status.closed_unknown_at is None
                and not status.submission_blocked)

    operation = "managed_worker" if work.purpose == "generate" else "maintenance_worker"
    deadline = None
    if work.purpose != "generate":
        args.append("--maintenance")
    else:
        deadline = getattr(payload, "_deadline", None) or time.monotonic() + timeout
    worker_env = {WORKER_DEADLINE_ENV: str(deadline)} if deadline else {}
    if sqlite is not None:
        worker_env[BACKEND_ENV] = SQLITE_WORKER
    channel_args = worker_options(channel_args, **worker_env)
    failure = "worker_start_failed"
    exit_code = None
    key = work.account_id, work.lease_id
    child = None
    try:
        stdin = payload.model_dump_json(ensure_ascii=True) if payload else ""
        # Registration and cancellation are ordered. Check after registration so a
        # pause racing with process creation still stops the just-started worker.
        with defer_pool_timings(), _process_lock:
            if deadline is not None and time.monotonic() >= deadline:
                raise RequestDeadlineExceeded("Image request deadline exceeded before worker start")
            if getattr(work, "stop_event", None) and work.stop_event.is_set():
                raise RuntimeError("Maintenance stopped before worker start")
            with measure_pool_timing(operation, phase="spawn"):
                process = subprocess.Popen(args, stdin=subprocess.PIPE, text=True,
                                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **channel_args)
            child = _processes[key] = Child(process, timing_operation=operation)
        failure = "worker_failed"
        allowed = can_finish()
        try:
            with _process_lock:
                remaining = timeout if deadline is None else deadline - time.monotonic()
                if not allowed or child.cancelled:
                    failure = "worker_interrupted"
                    raise RuntimeError("Managed worker cancelled before communication")
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(args, timeout)
                # From this point, cancellation treats input as possibly sent.
            with measure_pool_timing(operation, phase="exit_wait"):
                stdout, _ = process.communicate(stdin, timeout=remaining)
            if deadline is not None:
                work.image_ipc_bytes = {"request": len(stdin), "response": len(stdout)}
        except subprocess.TimeoutExpired as exc:
            failure = "worker_timeout"
            diag.capture(work, exc, code=failure)
            raise RuntimeError("Managed worker deadline exceeded") from None
        exit_code = process.returncode
        child.exited.set()
        if child.cancelled:
            failure = "worker_interrupted"
            raise RuntimeError("Managed worker cancelled")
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
            elif sqlite is not None and exit_code == 1 and stdout.strip() == "upload_token_revoked":
                work.upload_token_revoked = work.image_route == "edit"
            elif sqlite is not None and exit_code == 1 and (error := SQLITE_WORKER_ERRORS.get(stdout.strip())):
                if error is RequestDeadlineExceeded:
                    failure = "worker_timeout"
                raise error("SQLite worker could not proceed")
            elif exit_code == 1:
                result_error = diag.result_error(work)
                if isinstance(result_error, ImageResultError) and result_error.reason == "result_poll_timeout":
                    raise result_error
            raise RuntimeError("Managed worker failed")
        if work.purpose != "generate":
            return None
        if not can_finish():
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
        if child is not None:
            if exit_code is None:
                with measure_pool_timing(operation, phase="cleanup_wait"):
                    if not stop_child(process, force=failure == "worker_timeout"):
                        work.image_outcome = failure
                        raise PendingExit(key, child, partial(finish, failure), sqlite=sqlite)
                exit_code = process.returncode
            with _process_lock:
                child.exited.set()
                child.finalizing = True
        try:
            finish(failure, exit_code)
        except PreSubmissionRejection:
            raise
        except Exception as exc:
            # A revoke after a committed undelivered settlement rejects only the response.
            if sqlite is not None and work.image_outcome == "lease_revoked" and work.image_lease == "released":
                raise
            record_settlement_failure(sqlite)
            if sqlite is not None:
                work.image_outcome = "settlement_failed"
                diag.capture(work, exc, code="settlement_failed")
            raise
        finally:
            if child is not None:
                unregister(key, child)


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
        # subprocess.run includes both startup and waiting for the child.
        with legacy_worker():
            run_timeout = remaining_time(payload)
            options = worker_options(channel_args, **{WORKER_DEADLINE_ENV: str(payload._deadline)})
            with measure_pool_timing("legacy_worker"):
                result = subprocess.run(
                    [sys.executable, "-m", "cgimg.http_worker", account_id],
                    input=stdin, text=True, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, timeout=run_timeout, **options,
                )
        trace.image_ipc_bytes = {"request": len(stdin), "response": len(result.stdout)}
        if result.returncode < 0:
            uncertain = True
            _settle_legacy(cooldown_account, account_id, seconds=900)
    except subprocess.TimeoutExpired:
        # The upstream may still be drawing after its local process is killed.
        uncertain = True
        trace.image_outcome = "worker_timeout"
        _settle_legacy(cooldown_account, account_id, seconds=900)
        diag.failure({}, "worker_timeout", trace)
        raise RuntimeError("image worker timed out; account temporarily cooling down") from None
    finally:
        if not uncertain:
            _settle_legacy(release_account, account_id, lease)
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


def _settle_legacy(action, *args, **kwargs):
    try:
        with measure_pool_timing("legacy_worker", phase="settlement"):
            action(*args, **kwargs)
    except Exception:
        record_settlement_failure()
        raise


@dataclass(eq=False)
class Reservation:
    identifier: str
    aliases: set[str]
    approved: bool = False


@dataclass
class DispatchOutcome:
    """Optional request state shared by the dispatcher and HTTP adapter."""

    stop_reason: str | None = None
    disconnected: threading.Event = field(default_factory=threading.Event)


class _ClientDisconnected(Exception):
    """The HTTP client disconnected before the next wave was submitted."""


def _client_disconnected(payload):
    outcome = getattr(payload, "_dispatch_outcome", None)
    return outcome is not None and outcome.disconnected.is_set()


class Dispatcher:
    def __init__(self, max_concurrency=4, run_image=run_image, load_accounts=None, *,
                 batch_concurrency=4, admission_wait_secs=0, batch_two_canary_percent=0,
                 sqlite_ledger=None, run_claimed=None):
        if not 1 <= max_concurrency <= 128:
            raise ValueError("CGIMG_MAX_CONCURRENCY must be between 1 and 128")
        if type(batch_concurrency) is not int or not 1 <= batch_concurrency <= 4:
            raise ValueError("CGIMG_BATCH_CONCURRENCY must be between 1 and 4")
        if type(admission_wait_secs) is not int or not 0 <= admission_wait_secs <= 120:
            raise ValueError("CGIMG_ADMISSION_WAIT_SECS must be between 0 and 120")
        if type(batch_two_canary_percent) is not int or not 0 <= batch_two_canary_percent <= 100:
            raise ValueError("CGIMG_BATCH_TWO_CANARY_PERCENT must be between 0 and 100")
        if ((sqlite_ledger is None) != (run_claimed is None)
                or (sqlite_ledger is not None and (sqlite_ledger._write_gate is None or load_accounts is not None))):
            raise ValueError("SQLite dispatch requires a guarded ledger and a claimed-attempt runner")
        http_upscale_slots.concurrency()
        inference_threads()
        self.max_concurrency = max_concurrency
        self.batch_concurrency = batch_concurrency
        self.batch_two_canary_percent = batch_two_canary_percent
        self.admission_wait_secs = admission_wait_secs
        self.admission_waiters = min(max_concurrency, 8) if admission_wait_secs else 0
        self._waiting_for_admission = 0
        self._storage_waiters = 0
        self._active_requests = 0
        self._run = run_image
        self._load = load_accounts
        self._sqlite_ledger = sqlite_ledger
        self._run_claimed = run_claimed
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

    def wake_waiters(self):
        with self._lock:
            self._lock.notify_all()

    def _reserve(self, count, rejected_aliases, timings, check_deadline=None):
        with self._lock:
            slots = min(count, self.max_concurrency - len(self._active))
            if slots <= 0:
                raise CapacityError("All image workers are busy.", reason="worker_limit",
                                    active_workers=len(self._active), max_workers=self.max_concurrency)
            counts = {}
            if self._load is None:
                pool = load_dispatch_pool(blocking=False)
                timings["pool_lock_wait_ms"] += pool.lock_wait_ms
                if check_deadline:
                    check_deadline()
                if not pool.configured:
                    raise NoAccountsConfigured()
                counts["configured_rows"] = pool.configured
                counts["pool_lock_wait_ms"] = round(timings["pool_lock_wait_ms"], 3)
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
            if check_deadline:
                check_deadline()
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

    def _wait_for_storage(self, started, timings, check_deadline):
        # Count the failed lock attempt and the actual sleep against one request budget.
        storage_deadline = started + (_LOCK_WAIT_SECS - timings["pool_lock_wait_ms"] / 1000)
        try:
            remaining = check_deadline(storage_deadline)
            if (self._storage_waiters >= min(self.max_concurrency, 4)
                    or self._active_requests > self.max_concurrency + self.admission_waiters + 4):
                raise CapacityError("Dispatch storage busy.", reason="pool_lock_busy",
                                    pool_lock_stop="waiter_limit") from None
            self._storage_waiters += 1
            try:
                # Other processes cannot notify this condition when they unlock.
                self._lock.wait(min(remaining, _LOCK_RECHECK_SECS))
            finally:
                self._storage_waiters -= 1
            check_deadline(storage_deadline)
        finally:
            timings["pool_lock_wait_ms"] += (time.monotonic() - started) * 1000

    def _read_sqlite_candidates(self, count, rejected_aliases, deadline, operation):
        with measure_dispatch_mutex(self._lock, operation):
            active = self._active.copy()
            if len(active) >= self.max_concurrency:
                # Publication handles a still-full pool or retries if a slot opened.
                return active, [], {}
            last_used = self._last_used.copy()
        excluded = set()
        for reservation in active.values():
            excluded.update(reservation.aliases)
        statistics = {}
        with measure_pool_timing("sqlite_candidate_selection", busy_error=LedgerBusy):
            candidates = select_generation_candidates(self._sqlite_ledger, count, deadline=deadline,
                                                      excluded_aliases=excluded, last_used=last_used,
                                                      rejected_aliases=rejected_aliases, active_account_ids=active,
                                                      statistics=statistics)
        return active, candidates, statistics

    def _reserve_sqlite(self, count, active, candidates, statistics):
        # The SQLite read ran without the condition lock. Validate the local view again.
        slots = min(count, self.max_concurrency - len(self._active))
        if slots <= 0:
            raise CapacityError("All image workers are busy.", reason="worker_limit",
                                active_workers=len(self._active), max_workers=self.max_concurrency)
        used = set().union(*(res.aliases for res in self._active.values()))
        chosen = [Reservation(candidate.account_id, set(candidate.aliases)) for candidate in candidates
                  if candidate.account_id not in self._active and candidate.aliases.isdisjoint(used)][:slots]
        if not chosen and active != self._active:
            return None
        if not chosen:
            if statistics.get("configured_rows") == 0:
                raise NoAccountsConfigured()
            raise CapacityError("No idle account with available quota hints.", reason="no_eligible_accounts",
                                active_workers=len(active), max_workers=self.max_concurrency, **statistics)
        now = time.monotonic()
        for reservation in chosen:
            self._active[reservation.identifier] = reservation
            self._last_used[reservation.identifier] = now
        return chosen

    def _reserve_with_wait(self, count, rejected_aliases, payload, timings, wait_phase, *, continuation):
        operation = "reserve_continuation" if continuation else "reserve_initial"
        deadline = payload._deadline
        capacity_error = None
        sqlite = self._sqlite_ledger is not None

        def check_deadline(storage_deadline=float("inf")):
            if _client_disconnected(payload):
                raise _ClientDisconnected()
            # Reacquiring the condition can carry us past more than one limit.
            now = time.monotonic()
            if storage_deadline < deadline and now >= storage_deadline:
                raise CapacityError("Dispatch storage busy.", reason="pool_lock_busy",
                                    pool_lock_stop="budget_elapsed") from None
            if now >= deadline:
                if deadline < payload._deadline:
                    raise capacity_error
                raise RequestDeadlineExceeded("Image request deadline exceeded")
            return min(deadline, storage_deadline) - now

        outer_lock = nullcontext() if sqlite else measure_dispatch_mutex(self._lock, operation)
        with measure_pool_timing(operation), outer_lock:
            try:
                while True:
                    check_deadline()
                    started = time.monotonic()
                    snapshot = None
                    if sqlite:
                        try:
                            snapshot = self._read_sqlite_candidates(count, rejected_aliases, deadline, operation)
                        except RequestDeadlineExceeded:
                            check_deadline()
                            raise
                        except LedgerBusy:
                            pass
                    publish_lock = measure_dispatch_mutex(self._lock, operation) if sqlite else nullcontext()
                    with publish_lock:
                        try:
                            if not sqlite:
                                return self._reserve(count, rejected_aliases, timings, check_deadline)
                            check_deadline()
                            if snapshot is None:
                                raise PoolLockBusy()
                            chosen = self._reserve_sqlite(count, *snapshot)
                            if chosen is not None:
                                return chosen
                        except PoolLockBusy:
                            observed_at = time.time()
                            timings.setdefault("pool_lock_first_busy_at", observed_at)
                            timings["pool_lock_last_busy_at"] = observed_at
                            self._wait_for_storage(started, timings, check_deadline)
                        except CapacityError as exc:
                            if exc is capacity_error:
                                raise
                            blocked = _BUSY_ALTERNATIVES & exc.snapshot.get("excluded_rows", {}).keys()
                            if exc.snapshot["reason"] != "worker_limit" and not blocked:
                                raise
                            if continuation:
                                if not self._active:
                                    raise
                            else:
                                if capacity_error is None:
                                    if self._waiting_for_admission >= self.admission_waiters:
                                        raise
                                    self._waiting_for_admission += 1
                                    deadline = min(deadline, time.monotonic() + self.admission_wait_secs)
                                capacity_error = exc
                            remaining = check_deadline()
                            if blocked and not continuation:
                                remaining = min(remaining, 1)
                            started = time.monotonic()
                            try:
                                self._lock.wait(remaining)
                            finally:
                                timings[wait_phase] += (time.monotonic() - started) * 1000
            finally:
                if capacity_error is not None:
                    with self._lock:
                        self._waiting_for_admission -= 1

    def _execute_sqlite(self, reservation, payload):
        ledger = self._sqlite_ledger
        expires_at = time.time() + remaining_time(payload)
        attempt = claim_generation(ledger, reservation.identifier, expires_at,
                                   expected_aliases=reservation.aliases, monotonic_deadline=payload._deadline)
        if attempt is None:
            remaining_time(payload)
            raise PreSubmissionRejection("lease_conflict")
        try:
            remaining_time(payload)
        except RequestDeadlineExceeded:
            try:
                settled = finish_generation(ledger, attempt, "not_sent", worker_exited=True)
            except LedgerUnavailable:
                settled = False
            if not settled:
                record_settlement_failure((ledger, attempt))
            raise
        # The runner owns launch, confirmed exit, and settlement from this point.
        return self._run_claimed(attempt, payload)

    def _execute(self, reservation, payload):
        with self._lock:
            if (self._active.get(reservation.identifier) is not reservation or not reservation.approved):
                return []
        deferred = False
        try:
            remaining_time(payload)
            if self._sqlite_ledger is not None:
                return self._execute_sqlite(reservation, payload)
            return self._run(reservation.identifier, payload)
        except PendingExit as pending:
            deferred = True
            pending.done.add_done_callback(lambda _: self._release(reservation))
            raise
        finally:
            if not deferred:
                self._release(reservation)

    def _release(self, reservation):
        with self._lock:
            if self._active.get(reservation.identifier) is reservation:
                self._active.pop(reservation.identifier)
                self._lock.notify_all()

    def _submit_batch(self, reservations, payload):
        futures = {}
        with self._lock:
            if _client_disconnected(payload):
                for reservation in reservations:
                    self._release(reservation)
                raise _ClientDisconnected()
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
                    reservations = self._reserve_with_wait(
                        limit, excluded_aliases, payload, timings, wait_phase,
                        continuation=self.batch_concurrency == 1 and continuing)
                except _ClientDisconnected:
                    raise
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
                    # Other capacity details are logged by the HTTP rejection handler.
                    if "pool_lock_stop" not in capacity:
                        capacity = {}
                    raise
                futures, submit_error = self._submit_batch(reservations, payload)
                max_wave_size = max(max_wave_size, len(futures))
                other_failures = {"submit_failed"} if submit_error is not None else set()
                result_errors = set()
                store_failure = None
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
                    except LedgerUnavailable as exc:
                        if store_failure is None or isinstance(store_failure, LedgerBusy):
                            store_failure = exc
                    except Exception:
                        other_failures.add("worker_failed")
                if store_failure is not None:
                    # A sibling may have submitted even if this claim did not.
                    busy = isinstance(store_failure, LedgerBusy) and not (
                        other_failures or result_errors or upscale_error or deadline_error)
                    stop_reason = "pool_lock_busy" if busy else "account_store_unavailable"
                    if data:
                        return data
                    if busy:
                        raise CapacityError("Dispatch storage busy.", reason=stop_reason) from None
                    raise store_failure
                failure = _batch_failure(
                    has_images=bool(data), other_failures=other_failures, result_errors=result_errors,
                    upscale_failed=upscale_error is not None, deadline_exceeded=deadline_error is not None,
                    auth_invalid=bool(rejection_counts["auth_invalid"]),
                )
                if failure is not None:
                    stop_reason, error = failure
                    if error is None:
                        return data
                    if error is SuperResolutionError:
                        raise upscale_error
                    if error is AuthenticationUnavailable:
                        raise AuthenticationUnavailable("No time remains for account reselection")
                    if error is RequestDeadlineExceeded:
                        raise deadline_error
                    if error is ImageResultError:
                        raise ImageResultError(next(iter(result_errors)))
                    raise RuntimeError("No image worker succeeded") from submit_error
                if rejected:
                    auth_retry = self._sqlite_ledger is not None and rejection_counts["auth_invalid"]
                    if retry_rounds >= (1 if auth_retry else _MAX_RESELECTION_ROUNDS):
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
        except _ClientDisconnected:
            stop_reason = "client_disconnected"
            return data
        except RequestDeadlineExceeded:
            stop_reason = stop_reason or "request_deadline"
            raise
        finally:
            if (outcome := getattr(payload, "_dispatch_outcome", None)) is not None:
                outcome.stop_reason = stop_reason
            with self._lock:
                self._active_requests -= 1
            admission = {name: round(value, 3) for name, value in timings.items() if name.endswith("_ms")}
            if stop_reason == "pool_lock_busy":
                for name in ("pool_lock_first_busy_at", "pool_lock_last_busy_at"):
                    if name in timings:
                        admission[name] = datetime.fromtimestamp(timings[name], UTC).isoformat(timespec="milliseconds")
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
        return drain_pending()
