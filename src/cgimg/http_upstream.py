"""Managed upstream account checks, rotation, and image execution."""
from __future__ import annotations

from dataclasses import dataclass, replace
from functools import partial
import logging
import math
import re
import time

from cgimg import http_diagnostics as diag, http_managed as managed
from cgimg.auth import reset_at, tokens
from cgimg.http_image_poll import poll_policy_error
from cgimg.http_upstream_transport import _safe_json, classify, install_hooks
from cgimg.http_upstream_errors import UpstreamHTTPError, transport_code

Issue = managed.UpstreamIssue
logging.getLogger("chatgpt2api").disabled = True


@dataclass(frozen=True)
class Proof:
    user_id: str
    email: str
    workspace_id: str
    remaining: int
    reset: str | None
    total: int | None = None


def _new_backend(access_token, work):
    import cgimg._vendor_path  # noqa: F401
    from services.openai_backend_api import OpenAIBackendAPI
    # Account lookup only supplies optional transport hints. It must never select,
    # refresh, or fall back to another account for managed work.
    return install_hooks(OpenAIBackendAPI(access_token=access_token), work)


def parse_proof(me, account, init):
    if (not isinstance(me, dict) or not managed.nonblank(me.get("id"))
            or not managed.nonblank(me.get("email"))):
        raise Issue("identity_conflict", "identity", "web_me", "identity_mismatch")
    if not isinstance(account, dict) or not managed.nonblank(account.get("plan_type")):
        raise Issue("plan_unconfirmed", "plan", "web_accounts", "plan_missing")
    if account.get("is_deactivated") is True:
        raise Issue("workspace_issue", "plan", "web_accounts", "deactivated_workspace")
    plan = account["plan_type"].lower()
    # A verified Free default account can omit account_structure. Reject an
    # explicit conflict and keep the personal marker required for paid evidence.
    default_structure = "personal" if plan == "free" else None
    if (account.get("account_structure", default_structure) != "personal"
            or not managed.nonblank(account.get("account_id"))):
        raise Issue("plan_unconfirmed", "plan", "web_accounts", "plan_conflict")
    if plan != "free":
        if plan in {"plus", "pro", "team", "business", "enterprise", "edu"}:
            raise Issue("plan_paid", "plan", "web_accounts", "paid_plan")
        raise Issue("plan_unconfirmed", "plan", "web_accounts", "plan_conflict")
    entries = init.get("limits_progress") if isinstance(init, dict) else None
    quotas = [entry for entry in entries if isinstance(entry, dict) and entry.get("feature_name") == "image_gen"] if isinstance(entries, list) else []
    if len(quotas) != 1 or not managed.safe_int(quotas[0].get("remaining")):
        raise Issue("plan_unconfirmed", "quota", "web_conversation_init", "quota_unknown")
    now = time.time()
    reset = reset_at._parse(quotas[0].get("reset_after"), now)
    reset = managed.timestamp(reset) if reset is not None and math.isfinite(reset) and reset <= now + 7 * 86400 else None
    total = quotas[0].get("total")
    if not managed.safe_int(total, quotas[0]["remaining"]):
        total = None
    return Proof(me["id"].strip(), me["email"].strip(), account["account_id"].strip(),
                 quotas[0]["remaining"], reset, total)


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
    backend = _new_backend(token, work)
    try:
        return parse_proof(backend._get_me(), backend._get_default_account(), backend._get_conversation_init())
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
    from services.openai_backend_api import ImagePollTimeoutError, ImageStreamHardTimeoutError, OpenAIBackendAPI
    token = refresh_if_due(work)
    diag.enter(work, "prepare")
    backend = _new_backend(token, work)
    if (deadline := getattr(work, "deadline", None)) is not None:
        poll = backend._poll_image_results

        def poll_result(conversation_id, timeout_secs=120.0, *args, **kwargs):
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
    backend._find_content_policy_error_in_conversation = partial(
        poll_policy_error, prompt=request.prompt, check=OpenAIBackendAPI._find_content_policy_error_in_conversation)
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
    try:
        for output in conversation.stream_image_outputs(backend, request):
            last_id = output.conversation_id or last_id
            success |= output.kind == "result"
            yield output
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
