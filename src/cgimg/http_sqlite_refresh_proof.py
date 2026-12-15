"""Verify the candidate OAuth token before installing it in the SQLite ledger."""
from contextlib import suppress
import time
from urllib.parse import urlsplit

from cgimg import http_diagnostics as diag
from cgimg.http_account_proof import Proof, validate_account, validate_identity
from cgimg.http_capacity import RequestDeadlineExceeded
from cgimg.http_sqlite_ledger import LedgerUnavailable
from cgimg.http_upstream_errors import transport_code
from cgimg.http_upstream_transport import _safe_json, classify


_IDENTITY_READS = {
    "/backend-api/me": ("identity", "web_me"),
    "/backend-api/accounts/check/v4-2023-04-27": ("plan", "web_accounts"),
}


def remaining_refresh_time(work, reservation):
    remaining = min(work.deadline - time.monotonic(), reservation.expires_at - time.time())
    if remaining < 0.001:
        raise RequestDeadlineExceeded("Credential refresh deadline exceeded")
    return remaining


def read_refresh_identity(work, reservation, access_token):
    from services.openai_backend_api import OpenAIBackendAPI

    work.bind_vendor_account(candidate_access_token=access_token)
    try:
        backend = OpenAIBackendAPI(access_token=access_token)
        original_request = backend.session.request

        def read_only_request(method, url, **kwargs):
            parsed = urlsplit(url)
            route = _IDENTITY_READS.get(parsed.path)
            if (method.upper() != "GET" or parsed.scheme != "https" or parsed.netloc != "chatgpt.com"
                    or route is None):
                raise LedgerUnavailable("Credential verification requires an identity read")
            headers = {key: value for key, value in (kwargs.get("headers") or {}).items()
                       if key.lower() != "authorization"}
            kwargs["headers"] = {**headers, "Authorization": f"Bearer {access_token}"}
            kwargs["allow_redirects"] = False
            kwargs["timeout"] = min(kwargs.get("timeout") or 20, remaining_refresh_time(work, reservation))
            stage, endpoint = route
            try:
                response = original_request(method, url, **kwargs)
            except Exception as exc:
                with suppress(Exception):
                    diag.capture(work, exc, stage=stage, code=transport_code(exc, "upstream_transport_error"))
                raise
            if response.status_code != 200:
                # The vendor raises a generic exception for most HTTP failures.
                with suppress(Exception):
                    status = response.status_code
                    payload = _safe_json(response, reject_duplicates=True) if status >= 400 else {}
                    issue = classify(status, payload, stage, endpoint)
                    diag.capture(work, issue, stage=stage,
                                 code=issue.code if issue else "upstream_http_error", status=status)
            return response

        backend.session.request = read_only_request
        try:
            diag.enter(work, "identity")
            identity = reservation.expected_identity
            me = backend._get_me()
            if "workspace_id" not in identity:
                user_id, email = validate_identity(me)
                return Proof(user_id, email, "", None, None)
            user_id, email = validate_identity(me, identity)
            diag.enter(work, "plan")
            workspace = validate_account(backend._get_default_account(), identity, observed_user=user_id)
            return Proof(user_id, email, workspace, None, None)
        finally:
            backend.close()
    finally:
        work.bind_vendor_account()
