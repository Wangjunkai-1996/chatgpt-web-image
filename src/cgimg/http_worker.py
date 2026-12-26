"""One isolated image job. Only the selected account is visible to its pool."""
import json
import os
import sys
from types import SimpleNamespace

from cgimg.http_account_backend import BACKEND_ENV, JSON, SQLITE_WORKER, configured_backend
from cgimg.http_accounts import _path, bind_account, seed_pool_hint
from cgimg.http_image_trace import ImageResultError, WORKER_DEADLINE_ENV
from cgimg.http_release import WriteDenied, configured_gate


def _check_release_permission():
    if configured_backend() != JSON:
        raise WriteDenied("HTTP worker cannot run against a read-only backend")
    gate = configured_gate(_path())
    if gate is not None:
        if not gate.worker_admitted():
            raise WriteDenied("HTTP worker was not admitted")
        with gate.write():
            pass


def main():
    if sys.argv[1:2] == ["--sqlite-generation"]:
        return _sqlite_generation()
    if len(sys.argv) >= 3:
        from cgimg import http_diagnostics as diag
        work = None
        try:
            from cgimg import http_managed
            _check_release_permission()
            work = http_managed.open_work(sys.argv[1], sys.argv[2])
            diag.attach(work)
            if len(sys.argv) == 4 and sys.argv[3] == "--maintenance":
                from cgimg import http_upstream
                return http_upstream.perform_maintenance(work)
            deadline = os.environ.get(WORKER_DEADLINE_ENV)
            if deadline is not None:
                work.deadline = float(deadline)
            return _generate(work)
        except Exception as exc:
            if work is not None:
                diag.capture(work, exc)
            elif len(sys.argv) == 3:
                startup = SimpleNamespace(purpose="generate")
                diag.attach(startup)
                diag.capture(startup, exc, code="worker_start_failed")
            raise
    from cgimg import http_diagnostics as diag
    trace = SimpleNamespace(purpose="generate")
    diag.attach(trace)
    try:
        _check_release_permission()
        bind_account(sys.argv[1])
    except Exception as exc:
        diag.capture(trace, exc, code="worker_start_failed")
        raise
    _generate(None, trace=trace)


def _sqlite_generation():
    from cgimg import http_diagnostics as diag
    from cgimg.http_managed_outcome import UpstreamIssue
    from cgimg.http_sqlite_generation import GenerationAttempt
    from cgimg.http_sqlite_ledger import LedgerIdentity
    from cgimg.http_sqlite_worker import SqliteTransportWork, open_sqlite_worker

    work = None
    try:
        if os.environ.get(BACKEND_ENV) != SQLITE_WORKER:
            raise WriteDenied("The SQLite worker requires a guarded runtime")
        directory, ledger_id, batch_id, version, permit, *attempt = sys.argv[2:]
        startup = open_sqlite_worker(directory, LedgerIdentity(ledger_id, batch_id, int(version)), permit,
                                     GenerationAttempt(*attempt), deadline=float(os.environ[WORKER_DEADLINE_ENV]))
        work = SqliteTransportWork(startup)
        diag.attach(work)
        return _generate(work)
    except Exception as exc:
        if work is None:
            work = SimpleNamespace(purpose="generate")
            diag.attach(work)
            diag.capture(work, exc, code="worker_start_failed")
        elif isinstance(exc, UpstreamIssue):
            diag.capture(work, exc, stage=exc.stage, code=exc.code, status=exc.status)
        else:
            diag.capture(work, exc)
        raise


def _generate(work, *, trace=None):
    from cgimg import http_diagnostics as diag
    from cgimg.http_api import ImageEditRequest, ImageRequest
    from cgimg.http_generate import generate_images
    from cgimg.http_sqlite_worker import SqliteTransportWork
    if work is None:
        seed_pool_hint()
    elif isinstance(work, SqliteTransportWork):
        work.bind_vendor_account()
    try:
        with diag.measure(work if work is not None else trace, "worker_io"):
            raw = json.load(sys.stdin)
            request_type = ImageEditRequest if isinstance(raw, dict) and "reference_images" in raw else ImageRequest
            payload = request_type.model_validate(raw)
        if payload.n != 1:
            raise ValueError("a worker handles exactly one image")
    except ValueError as exc:
        if work is not None:
            diag.capture(work, exc, code="worker_protocol_error")
        raise
    options = {"trace": trace} if trace is not None else {}
    try:
        data = generate_images(payload, work=work, **options)
    except ImageResultError as exc:
        diag.capture(work or trace, exc, code="no_image", terminal_reason=exc.reason)
        data = []
    with diag.measure(work if work is not None else trace, "worker_io"):
        print(json.dumps({"data": data}))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        from cgimg.http_capacity import PreSubmissionRejection
        from cgimg.http_image_output import InvalidImageOutput
        from cgimg.http_sqlite_worker import SQLITE_WORKER_ERRORS
        from cgimg.super_resolution import SuperResolutionError
        if isinstance(exc, PreSubmissionRejection) and exc.reason in {"quota_zero", "quota_stale"}:
            print(exc.reason)
        elif (sys.argv[1:2] == ["--sqlite-generation"] and isinstance(exc, PreSubmissionRejection)
              and exc.reason == "upload_token_revoked"):
            print(exc.reason)
        elif isinstance(exc, InvalidImageOutput):
            print("invalid_image")
        elif isinstance(exc, SuperResolutionError):
            print("upscale_failed")
        elif sys.argv[1:2] == ["--sqlite-generation"]:
            for marker, error in SQLITE_WORKER_ERRORS.items():
                if isinstance(exc, error) or (marker == "sqlite_storage_unavailable" and isinstance(exc, WriteDenied)):
                    print(marker)
                    break
        # No upstream body, prompt or credentials are emitted on a failed job.
        sys.exit(1)
