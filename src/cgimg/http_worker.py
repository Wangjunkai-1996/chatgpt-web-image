"""One isolated image job. Only the selected account is visible to its pool."""
import json
import os
import sys
from types import SimpleNamespace

from cgimg.http_accounts import _path, bind_account, seed_pool_hint
from cgimg.http_image_trace import ImageResultError, WORKER_DEADLINE_ENV
from cgimg.http_release import WriteDenied, configured_gate


def _check_release_permission():
    gate = configured_gate(_path())
    if gate is not None:
        if not gate.worker_admitted():
            raise WriteDenied("HTTP worker was not admitted")
        with gate.write():
            pass


def main():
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


def _generate(work, *, trace=None):
    from cgimg import http_diagnostics as diag
    from cgimg.http_api import ImageEditRequest, ImageRequest
    from cgimg.http_generate import generate_images
    if work is None:
        seed_pool_hint()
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
        from cgimg.super_resolution import SuperResolutionError
        if isinstance(exc, PreSubmissionRejection) and exc.reason in {"quota_zero", "quota_stale"}:
            print(exc.reason)
        elif isinstance(exc, InvalidImageOutput):
            print("invalid_image")
        elif isinstance(exc, SuperResolutionError):
            print("upscale_failed")
        # No upstream body, prompt or credentials are emitted on a failed job.
        sys.exit(1)
