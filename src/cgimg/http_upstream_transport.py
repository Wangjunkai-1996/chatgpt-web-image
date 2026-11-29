"""Trusted first-party evidence and generation submission guard."""
from __future__ import annotations

from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
import json
from urllib.parse import urlsplit

from cgimg import http_managed as managed

Issue = managed.UpstreamIssue


def _close_rejected_stream(response):
    try:
        response.close()
    except Exception:
        # Preserve the observed upstream failure even if stream cleanup fails.
        pass


def _safe_json(response):
    try:
        text = response.text
        if not isinstance(text, str) or len(text) > 65536:
            return {}
        payload = json.loads(text)
        return payload if isinstance(payload, dict) else {}
    except (ValueError, TypeError, UnicodeError):
        return {}


def _error_code(payload):
    # Never classify ordinary message content or exception text.
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if isinstance(error, dict):
        value = error.get("code") or error.get("type")
    elif isinstance(error, str):
        value = error
    elif payload.get("type") == "error":
        value = payload.get("code")
    else:
        return None
    return value if isinstance(value, str) and value in managed.OBSERVATION_CODES else None


def _retry_after(value):
    try:
        result = int(value)
    except (ValueError, TypeError):
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=UTC)
            result = int((date - datetime.now(UTC)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return None
    return max(60, min(result, 86400))


def classify(status, payload, stage, endpoint, retry_after=None):
    code = _error_code(payload)
    oauth = endpoint == "web_oauth_refresh"
    if oauth and status in {400, 401} and code in {"invalid_grant", "token_revoked"}:
        return Issue("auth_invalid", stage, endpoint, code, status)
    if oauth and (status == 401 or code == "invalid_client"):
        return Issue("integration_error", stage, endpoint, "invalid_client", status)
    if code in {"account_deleted", "account_deactivated"}:
        if endpoint in managed.TERMINAL_ENDPOINTS and status in {400, 401, 403, 404, 410}:
            return Issue("official_terminal", stage, endpoint, code, status, personal=True)
        return Issue("workspace_issue", stage, endpoint, code, status)
    if code == "deactivated_workspace":
        return Issue("workspace_issue", stage, endpoint, code, status)
    if code in {"payment_required", "subscription_expired"}:
        return Issue("plan_unconfirmed", stage, endpoint, code, status)
    if not oauth and code == "token_revoked" and (400 <= status < 500 or (status == 200 and endpoint == "web_generation")):
        return Issue("auth_invalid", stage, endpoint, code, status)
    if not oauth and status == 401:
        return Issue("auth_invalid", stage, endpoint, "upstream_401", status)
    if status == 429 or code == "quota_exhausted":
        return Issue("rate_limit", stage, endpoint, "quota_exhausted" if code == "quota_exhausted" else "upstream_429", status,
                     _retry_after(retry_after))
    if status == 403:
        return Issue("transient", stage, endpoint, "upstream_403", status)
    if status >= 500:
        return Issue("transient", stage, endpoint, "upstream_5xx", status)
    return None


def _endpoint(url):
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if (parsed.scheme != "https" or parsed.netloc != "chatgpt.com"
            or not parsed.path.startswith("/backend-api/")):
        return None
    path = parsed.path
    if path == "/backend-api/me":
        return "identity", "web_me"
    if path.startswith("/backend-api/accounts/"):
        return "plan", "web_accounts"
    if path == "/backend-api/conversation/init":
        return "quota", "web_conversation_init"
    if path.startswith("/backend-api/sentinel/chat-requirements/"):
        return "generate", "web_generation"
    if path == "/backend-api/f/conversation/prepare":
        return "generate", "web_generation"
    if path == "/backend-api/f/conversation":
        return "generate", "web_generation"
    if path == "/backend-api/files" or (path.startswith("/backend-api/files/") and path.endswith("/uploaded")):
        return "generate", "web_generation"
    if path.startswith(("/backend-api/conversation/", "/backend-api/conversations",
                        "/backend-api/tasks/", "/backend-api/image_gen/")):
        return "poll", "web_poll"
    if path.startswith(("/backend-api/files/", "/backend-api/estuary/")):
        return "download", "web_download"
    return None


def install_hooks(backend, work):
    request = backend.session.request
    stream = backend._stream_picture_conversation
    halted = False

    def report(issue):
        nonlocal halted
        # Persist before allowing the vendor to catch or suppress the exception.
        managed.record_issue(work, issue)
        halted = True

    def guarded_request(method, url, **kwargs):
        if halted:
            raise RuntimeError("Managed upstream request stopped")
        managed.snapshot(work)
        endpoint = _endpoint(url)
        parsed = urlsplit(url)
        # Never forward the default bearer token to signed download origins.
        if parsed.scheme != "https" or parsed.netloc != "chatgpt.com":
            kwargs["headers"] = {**dict(kwargs.get("headers") or {}), "Authorization": ""}
        kwargs["allow_redirects"] = False
        headers = {key.lower(): value for key, value in backend.session.headers.items()}
        headers.update({key.lower(): value for key, value in (kwargs.get("headers") or {}).items()})
        expected = "Bearer " + backend.access_token
        trusted = endpoint and headers.get("authorization") == expected
        if parsed.scheme == "https" and parsed.netloc == "chatgpt.com" and (
                parsed.path == "/backend-api/f/conversation"):
            if str(method).upper() != "POST" or not trusted:
                raise RuntimeError("Untrusted image submission")
            managed.mark_submit(work)
        try:
            response = request(method, url, **kwargs)
        except Exception:
            if trusted:
                report(Issue("transient", *endpoint, "upstream_timeout"))
            raise
        if trusted:
            status = response.status_code
            payload = _safe_json(response) if status >= 400 else {}
            issue = classify(status, payload, *endpoint, response.headers.get("Retry-After"))
            if issue:
                # A download failure cannot establish account revocation or deletion.
                if endpoint[0] == "download" and issue.kind in {"auth_invalid", "official_terminal"}:
                    issue = Issue("transient", *endpoint, "upstream_403", status)
                if kwargs.get("stream"):
                    _close_rejected_stream(response)
                report(issue)
                raise issue
            if status >= 300:
                if kwargs.get("stream"):
                    _close_rejected_stream(response)
                report(Issue("transient", *endpoint, "upstream_403", status))
                raise RuntimeError("Managed upstream response rejected")
        return response

    def guarded_stream(*args, **kwargs):
        for raw in stream(*args, **kwargs):
            try:
                payload = json.loads(raw) if isinstance(raw, str) and len(raw) <= 65536 else {}
            except ValueError:
                payload = {}
            issue = classify(200, payload, "generate", "web_generation")
            if issue:
                report(issue)
                raise issue
            yield raw

    backend.session.request = guarded_request
    backend._stream_picture_conversation = guarded_stream
    return backend
