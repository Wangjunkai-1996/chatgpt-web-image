"""Trusted first-party evidence and generation submission guard."""
from __future__ import annotations

from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
import json
from queue import Empty
import time
from urllib.parse import urlsplit

from curl_cffi import CurlOpt

from cgimg import http_diagnostics as diag, http_managed as managed
from cgimg.http_accounts import _unique_object
from cgimg.http_capacity import PreSubmissionRejection
from cgimg.http_image_trace import ImageResultError, request_id
from cgimg.http_managed_schema import _uuid
from cgimg.http_poll_trace import checkpoint
from cgimg.http_upstream_errors import RECOVERY_READ_ERRORS, transport_code

Issue = managed.UpstreamIssue


def _close_rejected_stream(response):
    try:
        response.close()
    except Exception:
        # Preserve the observed upstream failure even if stream cleanup fails.
        pass


def _safe_json(response, *, reject_duplicates=False):
    try:
        text = response.text
        if not isinstance(text, str) or len(text) > 65536:
            return {}
        payload = json.loads(text, object_pairs_hook=_unique_object if reject_duplicates else None)
        return payload if isinstance(payload, dict) else {}
    except (ValueError, TypeError, RecursionError):
        return {}


def _rejected_submit_json(response, work):
    """Read only the rejected response through the bounded curl_cffi stream queue."""
    from curl_cffi.requests.models import Response, STREAM_END

    if not isinstance(response, Response) or response.queue is None:
        return _safe_json(response, reject_duplicates=True)
    deadline = min(time.monotonic() + 0.25, getattr(work, "deadline", float("inf")))
    body = bytearray()
    try:
        while (remaining := deadline - time.monotonic()) > 0:
            chunk = response.queue.get(timeout=remaining)
            if chunk is STREAM_END:
                payload = json.loads(body, object_pairs_hook=_unique_object)
                return payload if isinstance(payload, dict) else {}
            if not isinstance(chunk, bytes) or len(body) + len(chunk) > 65536:
                break
            body.extend(chunk)
    except (Empty, ValueError, TypeError, RecursionError):
        pass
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
    if isinstance(value, str) and (value in managed.OBSERVATION_CODES or value == "content_policy_violation"):
        return value
    return None


def _explicit_quota_rejection(payload):
    if payload.keys() != {"error"} or not isinstance(error := payload["error"], dict):
        return False
    return (error.keys() <= {"code", "type", "message", "param"}
            and error.get("code") == "quota_exhausted"
            and ("type" not in error or error["type"] in ("quota_exhausted", "rate_limit_error"))
            and ("message" not in error or isinstance(error["message"], str))
            and error.get("param") is None)


def _retry_after_seconds(value):
    try:
        result = int(value)
    except (ValueError, TypeError):
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=UTC)
            result = (date - datetime.now(UTC)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return None
    return result


def _retry_after(value):
    seconds = _retry_after_seconds(value)
    return max(60, min(int(seconds), 86400)) if seconds is not None else None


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


def install_hooks(backend, work, *, sqlite_worker=False):
    request = backend.session.request
    stream = backend._stream_picture_conversation
    read_stream = getattr(backend, "_iter_sse_payloads_capped", None)
    halted = False
    poll_retry_used = False
    if sqlite_worker:
        from cgimg.http_sqlite_worker import SqliteTransportWork

        if not isinstance(work, SqliteTransportWork):
            raise ValueError("SQLite transport requires an admitted SQLite worker")

    def snapshot():
        if sqlite_worker:
            return work.snapshot(backend.access_token)
        return managed.snapshot(work)

    def may_have_submitted():
        return snapshot() if sqlite_worker else managed.may_have_submitted(work)

    def retry_poll(method, url, kwargs, issue, retry_after=None):
        nonlocal poll_retry_used
        poll = getattr(work, "result_poll", None)
        timeout = kwargs.get("timeout")
        if (poll is None or poll_retry_used or work.purpose != "generate" or method.upper() != "GET"
                or poll[0] != url or kwargs.get("stream")
                or type(timeout) not in (int, float) or timeout < 0.001
                or (_retry_after_seconds(retry_after) or 0) > 0):
            return False
        deadline = poll[1]
        if (recovery_deadline := getattr(work, "image_recovery_deadline", None)) is not None:
            deadline = min(deadline, recovery_deadline)
        if deadline - time.monotonic() <= 1 or not may_have_submitted():
            return False
        poll_retry_used = True
        diag.poll_retry(work, issue.code, issue.status)
        time.sleep(1)
        snapshot()
        remaining = deadline - time.monotonic()
        # The transport converts seconds to an integer millisecond timeout.
        if remaining < 0.001:
            return False
        kwargs["timeout"] = min(timeout, remaining)
        return True

    def report(issue, cause=None, *, cleanup=False, rejected_submit=False):
        nonlocal halted

        def capture_issue():
            if (getattr(work, "image_recovery_deadline", None) is not None
                    and getattr(work, "upstream_evidence", {}).get("stream_state") == "hard_timeout"
                    and cause is not None and transport_code(cause) in RECOVERY_READ_ERRORS):
                # The optional read can fail while the original stream timeout remains decisive.
                if diag.current_stage(work) == "download":
                    # The URL resolver may swallow this transport error.
                    checkpoint(work, recovery="read_error", read_error=issue.code)
                return
            diag.capture(work, issue if cause is None else cause, code=issue.code, status=issue.status)

        if sqlite_worker:
            halted = True
            if not cleanup:
                capture_issue()
                work.record_issue(issue, rejected_submit=rejected_submit)
            return
        # Acceptance and maintenance still publish their existing account contract.
        if getattr(work, "purpose", None) != "generate" and issue.code not in managed.OBSERVATION_CODES:
            issue.code = "upstream_timeout" if issue.status is None else "upstream_403"
        # Persist before allowing the vendor to catch or suppress the exception.
        if cleanup:
            managed.record_issue(work, issue, generation_evidence=False)
        else:
            capture_issue()
            if rejected_submit:
                managed.record_issue(work, issue, rejected_submit=True)
            else:
                managed.record_issue(work, issue)
        halted = True

    def guarded_request(method, url, **kwargs):
        if halted:
            raise RuntimeError("Managed upstream request stopped")
        snapshot()
        recovery_deadline = getattr(work, "image_recovery_deadline", None)
        if recovery_deadline is not None and method.upper() != "GET":
            raise RuntimeError("Image result recovery only permits GET")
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
        # Optional conversation removal runs after generation and its failures
        # can affect the account while supplying no evidence about the image.
        cleanup = str(method).upper() == "PATCH" and endpoint == ("poll", "web_poll")
        if trusted and not cleanup:
            stage = endpoint[0]
            if stage == "generate" and parsed.path != "/backend-api/f/conversation":
                stage = "upload" if parsed.path.startswith("/backend-api/files") else "prepare"
            elif stage == "poll" and parsed.path.endswith("/download"):
                stage = "download"
            diag.enter(work, stage)
        submit = parsed.scheme == "https" and parsed.netloc == "chatgpt.com" and (
                parsed.path == "/backend-api/f/conversation")
        if submit:
            if str(method).upper() != "POST" or not trusted:
                raise RuntimeError("Untrusted image submission")
            if sqlite_worker:
                # Pin the header checked for this request before its database write.
                pinned = {key: value for key, value in (kwargs.get("headers") or {}).items()
                          if key.lower() != "authorization"}
                kwargs["headers"] = {**pinned, "Authorization": expected}
                work.mark_submit(expected.removeprefix("Bearer "))
            else:
                managed.mark_submit(work)
            if getattr(work, "purpose", None) == "generate":
                work.upstream_submit_trace_id = request_id(headers.get("x-oai-turn-trace-id"))
                if work.upstream_submit_trace_id:
                    diag.checkpoint_stream(work)
            match kwargs.get("json"):
                case {"messages": [{"id": message_id, "author": {"role": "user"}}]} if _uuid(message_id):
                    work.submitted_message_id = message_id
        while True:
            original_options = None
            stream_timeout = None
            if recovery_deadline is not None:
                remaining = recovery_deadline - time.monotonic()
                timeout = min(kwargs.get("timeout") or remaining, remaining)
                if timeout < 0.001:
                    raise TimeoutError("Image result recovery deadline expired")
                kwargs["timeout"] = timeout
                if kwargs.get("stream"):
                    stream_timeout = timeout
            elif submit and kwargs.get("stream") and hasattr(backend.session, "curl_options"):
                from services.config import config

                stream_timeout = config.image_poll_timeout_secs
                if (deadline := getattr(work, "deadline", None)) is not None:
                    stream_timeout = min(stream_timeout, deadline - time.monotonic())
                    if stream_timeout < 0.001:
                        raise TimeoutError("Image request deadline expired before transfer")
            if stream_timeout is not None:
                # close() can wait for the transfer thread. Bound curl itself, including stalled bodies.
                original_options = backend.session.curl_options
                timeout_ms = max(1, int(stream_timeout * 1000))
                backend.session.curl_options = {
                    **original_options,
                    CurlOpt.TIMEOUT_MS: min(original_options.get(CurlOpt.TIMEOUT_MS) or timeout_ms, timeout_ms),
                }
            try:
                response = request(method, url, **kwargs)
            except Exception as exc:
                if trusted:
                    code = transport_code(exc, "upstream_transport_error")
                    issue = Issue("transient", *endpoint, code)
                    if (code in {"upstream_connection_error", "upstream_timeout"}
                            and retry_poll(method, url, kwargs, issue)):
                        continue
                    report(issue, exc, cleanup=cleanup)
                raise
            finally:
                if original_options is not None:
                    backend.session.curl_options = original_options
            if not trusted:
                return response
            status = response.status_code
            if submit and status == 429:
                payload = _rejected_submit_json(response, work)
            else:
                payload = (_safe_json(response, reject_duplicates=sqlite_worker and status == 401)
                           if status >= 400 and not submit else {})
            retry_after = response.headers.get("Retry-After")
            issue = classify(status, payload, *endpoint, retry_after)
            if issue:
                if submit and status == 429:
                    try:
                        report(issue, rejected_submit=_explicit_quota_rejection(payload))
                    finally:
                        if kwargs.get("stream"):
                            _close_rejected_stream(response)
                    raise issue
                if (status in {500, 502, 503, 504} and issue.code == "upstream_5xx"
                        and _error_code(payload) is None and retry_poll(method, url, kwargs, issue, retry_after)):
                    continue
                # A download failure cannot establish account revocation or deletion.
                if endpoint[0] == "download" and issue.kind in {"auth_invalid", "official_terminal"}:
                    issue = Issue("transient", *endpoint, "upstream_http_error", status)
                if kwargs.get("stream"):
                    _close_rejected_stream(response)
                report(issue, cleanup=cleanup)
                # Only a trusted upload response can identify this credential as revoked.
                if (sqlite_worker and not cleanup and stage == "upload" and status == 401
                        and issue.code == "token_revoked" and isinstance(payload.get("error"), dict)
                        and payload["error"].get("code") == "token_revoked"):
                    raise PreSubmissionRejection("upload_token_revoked") from issue
                raise issue
            if status >= 300:
                if kwargs.get("stream"):
                    _close_rejected_stream(response)
                report(Issue("transient", *endpoint, "upstream_http_error", status), cleanup=cleanup)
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
            if isinstance(payload, dict) and payload.get("type") == "moderation":
                moderation = payload.get("moderation_response")
                if isinstance(moderation, dict) and moderation.get("blocked") is True:
                    # The upstream explicitly blocked this submission. Stop even if
                    # it emitted no human-readable message. Its charge is unknown.
                    raise ImageResultError("content_policy_violation")

    backend.session.request = guarded_request
    backend._stream_picture_conversation = guarded_stream
    if callable(read_stream) and getattr(work, "purpose", None) == "generate":
        from services.openai_backend_api import ImageStreamHardTimeoutError

        def observed_read(response, hard_cap_secs):
            evidence = getattr(work, "upstream_evidence", None)
            if evidence is not None:
                work.stream_read_started = time.monotonic()
                evidence.update(stream_state="reading", stream_events=0, stream_elapsed_ms=0,
                                stream_limit_ms=round(hard_cap_secs * 1000))
                diag.checkpoint_stream(work)
                close = getattr(response, "close", None)
                if callable(close):
                    def observed_close():
                        # Both the watchdog and the reader can close the same response.
                        response.close = close
                        if "close_start_ms" in evidence:
                            return close()
                        evidence["close_start_ms"] = round((time.monotonic() - work.stream_read_started) * 1000)
                        diag.checkpoint_stream(work)
                        try:
                            return close()
                        finally:
                            evidence["close_end_ms"] = round((time.monotonic() - work.stream_read_started) * 1000)
                            diag.checkpoint_stream(work)

                    response.close = observed_close
            deadline = time.monotonic() + hard_cap_secs
            try:
                yield from read_stream(response, hard_cap_secs)
            except ImageStreamHardTimeoutError:
                raise
            except Exception as exc:
                # The transfer clock starts before the first response headers.
                if transport_code(exc) == "upstream_timeout":
                    raise ImageStreamHardTimeoutError("Image stream transfer timed out") from exc
                raise
            # Closing a stalled transport at its deadline can surface as EOF.
            if time.monotonic() >= deadline and evidence is not None and not evidence.get("saw_done"):
                raise ImageStreamHardTimeoutError("Image event stream ended at its read deadline")

        backend._iter_sse_payloads_capped = observed_read
    return backend
