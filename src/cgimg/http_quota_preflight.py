"""Verify the last locally available image before starting a managed request."""
import time

from cgimg import http_diagnostics as diag
from cgimg.http_account_proof import parse_proof, validate_account, validate_identity
from cgimg.http_accounts import StoreUnavailable
from cgimg.http_capacity import PreSubmissionRejection
from cgimg.http_leases import LeaseBusy
from cgimg.http_managed_lease import last_image_identity
from cgimg.http_managed_outcome import UpstreamIssue, complete_generation_preflight, record_issue

PREFLIGHT_SECONDS = 20


def read_binding_proof(backend, expected_identity):
    me = backend._get_me()
    user_id, _ = validate_identity(me, expected_identity)
    account = backend._get_default_account()
    validate_account(account, expected_identity, observed_user=user_id)
    return parse_proof(me, account, backend._get_conversation_init(), expected_identity=expected_identity)


def preflight_last_image(work, backend):
    from cgimg.http_sqlite_ledger import LedgerUnavailable
    from cgimg.http_sqlite_worker import SqliteTransportWork

    sqlite = isinstance(work, SqliteTransportWork)
    expected_identity = work.last_image_identity() if sqlite else last_image_identity(work)
    if expected_identity is None:
        return
    deadline = time.monotonic() + PREFLIGHT_SECONDS
    if (worker_deadline := getattr(work, "deadline", None)) is not None:
        deadline = min(deadline, worker_deadline)
    request = backend.session.request

    def bounded_request(method, url, **kwargs):
        remaining = deadline - time.monotonic()
        if remaining < 0.001:
            raise TimeoutError("Last-image quota check deadline exceeded")
        kwargs["timeout"] = min(kwargs.get("timeout") or remaining, remaining)
        return request(method, url, **kwargs)

    backend.session.request = bounded_request
    work.quota_preflight_issue = None
    try:
        diag.enter(work, "quota")
        proof = read_binding_proof(backend, expected_identity)
        if time.monotonic() >= deadline:
            raise TimeoutError("Last-image quota check deadline exceeded")
        if sqlite:
            work.complete_preflight(proof)
        else:
            complete_generation_preflight(work, proof)
    except (LeaseBusy, StoreUnavailable, LedgerUnavailable):
        raise
    except Exception as exc:
        issue = work.quota_preflight_issue
        if issue is None:
            issue = exc if isinstance(exc, UpstreamIssue) else UpstreamIssue(
                "transient", "quota", "web_conversation_init",
                "upstream_timeout" if isinstance(exc, TimeoutError) else "quota_unknown")
            diag.capture(work, exc, stage=issue.stage, code=issue.code, status=issue.status)
            if sqlite:
                work.record_issue(issue, rejected_submit=False)
            else:
                record_issue(work, issue)
        if issue.kind in {"rate_limit", "transient", "integration_error"}:
            raise PreSubmissionRejection("quota_stale") from None
        raise
    finally:
        del work.quota_preflight_issue
        backend.session.request = request
    if proof.remaining == 0:
        diag.capture(work, None, stage="quota", code="quota_exhausted")
        raise PreSubmissionRejection("quota_zero")
