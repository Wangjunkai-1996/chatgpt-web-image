"""Managed upstream account checks, rotation, and image execution."""
from __future__ import annotations

from dataclasses import replace
import logging
import re
import time

from cgimg import http_diagnostics as diag, http_managed as managed
from cgimg.auth import tokens
from cgimg.http_account_proof import Proof, parse_proof, validate_account, validate_identity
from cgimg.http_image_poll import poll_policy_error
from cgimg.http_image_recovery import recover_image_result
from cgimg.http_upstream_transport import _safe_json, classify, install_hooks
from cgimg.http_upstream_errors import UpstreamHTTPError, transport_code

Issue = managed.UpstreamIssue
logging.getLogger("chatgpt2api").disabled = True


def _new_backend(access_token, work):
    import cgimg._vendor_path  # noqa: F401
    from services.openai_backend_api import OpenAIBackendAPI
    # Account lookup only supplies optional transport hints. It must never select,
    # refresh, or fall back to another account for managed work.
    return install_hooks(OpenAIBackendAPI(access_token=access_token), work)


def refresh_if_due(work):
    row, _ = managed.snapshot(work)
    token = row["access_token"]
    expiry = tokens._jwt_exp(token)
    if not expiry or expiry - time.time() > tokens._ACCESS_TOKEN_REFRESH_SKEW:
        return token
    diag.enter(work, "refresh")
    try:
        response = tokens.requests.post(
            tokens._TOKEN_URL,
            headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded",
                     "User-Agent": tokens._UA},
            data={"grant_type": "refresh_token", "refresh_token": row["refresh_token"],
                  "client_id": tokens._CLIENT_ID}, timeout=60, allow_redirects=False)
    except Exception as exc:
        code = transport_code(exc, "upstream_transport_error") if work.purpose == "generate" else "upstream_timeout"
        diag.capture(work, exc, code=code)
        issue = Issue("transient", "refresh", "web_oauth_refresh", code)
        managed.record_issue(work, issue)
        raise issue from None
    data = _safe_json(response)
    issue = classify(response.status_code, data, "refresh", "web_oauth_refresh",
                     response.headers.get("Retry-After"))
    if issue:
        diag.capture(work, issue, code=issue.code, status=issue.status)
        managed.record_issue(work, issue)
        raise issue
    if response.status_code != 200 or not managed.nonblank(data.get("access_token")):
        code = "upstream_http_error" if response.status_code != 200 else "upstream_response_invalid"
        if work.purpose != "generate":
            code = "invalid_client"
        issue = Issue("integration_error", "refresh", "web_oauth_refresh", code, response.status_code)
        diag.capture(work, issue, code=code, status=issue.status)
        managed.record_issue(work, issue)
        raise issue
    managed.rotate(work, data)
    return data["access_token"]


def inspect(work):
    row, m = managed.snapshot(work)
    token = m["pending"]["access_token"] if work.purpose == "validate" else refresh_if_due(work)
    expected_identity = {"email": m["pending"]["expected_email"] if work.purpose == "validate" else m["email"],
                         "user_id": m["web_user_id"], "workspace_id": m["workspace_id"]}
    backend = _new_backend(token, work)
    try:
        me = backend._get_me()
        user_id, _ = validate_identity(me, expected_identity)
        account = backend._get_default_account()
        validate_account(account, expected_identity, observed_user=user_id)
        return parse_proof(me, account, backend._get_conversation_init(), expected_identity=expected_identity)
    finally:
        backend.close()


def perform_maintenance(work):
    try:
        proof = inspect(work)
        if work.purpose == "validate":
            managed.complete_validation(work, proof)
        else:
            managed.complete_maintenance(work, proof)
    except Issue as issue:
        try:
            managed.record_issue(work, issue)
        except RuntimeError:
            pass
    except Exception:
        try:
            managed.record_issue(work, Issue("transient", "identity", "local_validation", "upstream_timeout"))
        except RuntimeError:
            pass
    finally:
        managed.release(work)


def outputs(work, request):
    from services.protocol import conversation
    from services.config import config
    from services.openai_backend_api import ImagePollTimeoutError, ImageStreamHardTimeoutError
    token = refresh_if_due(work)
    diag.enter(work, "prepare")
    backend = _new_backend(token, work)
    polled = False
    if (deadline := getattr(work, "deadline", None)) is not None:
        poll = backend._poll_image_results

        def poll_result(conversation_id, timeout_secs=120.0, *args, **kwargs):
            nonlocal polled
            polled = True
            if not isinstance(conversation_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", conversation_id):
                return poll(conversation_id, timeout_secs, *args, **kwargs)
            work.result_poll = (
                f"https://chatgpt.com/backend-api/conversation/{conversation_id}",
                min(deadline, time.monotonic() + timeout_secs),
            )
            try:
                return poll(conversation_id, timeout_secs, *args, **kwargs)
            finally:
                work.result_poll = None

        backend._poll_image_results = poll_result
    backend._find_content_policy_error_in_conversation = poll_policy_error
    stages = {"uploading": "upload", "bootstrapping": "prepare", "getting_token": "prepare",
              "preparing_conversation": "prepare", "starting_generation": "generate",
              "generating": "stream", "receiving_image": "download"}
    previous_progress = request.progress_callback

    def progress(step):
        if step in stages:
            diag.enter(work, stages[step])
        if previous_progress:
            previous_progress(step)

    backend.progress_callback = progress
    request = replace(request, progress_callback=progress)
    last_id = ""
    success = False
    last_output = None
    try:
        for output in conversation.stream_image_outputs(backend, request):
            last_output = output
            last_id = output.conversation_id or last_id
            success |= output.kind == "result"
            yield output
        if not success and not polled and deadline is not None:
            recovered = recover_image_result(work, backend, last_output)
            if recovered is not None:
                success = True
                yield recovered
    except Exception as exc:
        last_id = last_id or str(getattr(exc, "conversation_id", "") or "")
        status = exc.status_code if isinstance(exc, UpstreamHTTPError) else None
        stage = None
        if isinstance(exc, ImagePollTimeoutError):
            stage = "poll"
        elif isinstance(exc, ImageStreamHardTimeoutError):
            stage = "stream"
        diag.capture(work, exc, stage=stage, code=transport_code(exc), status=status)
        raise
    finally:
        try:
            if last_id and (config.image_remove_conversation_always or (
                    success and config.image_remove_conversation_after_result)):
                backend.delete_conversation(last_id)
        except Exception:
            pass
        backend.close()
