"""Managed upstream account checks, rotation, and image execution."""
from __future__ import annotations

from dataclasses import replace
import logging
import re
import time

from cgimg import http_diagnostics as diag, http_managed as managed
from cgimg.auth import tokens
from cgimg.http_account_proof import Proof, parse_proof
from cgimg.http_image_poll import poll_policy_error, poll_turn_error
from cgimg.http_image_recovery import recover_image_result
from cgimg.http_poll_trace import checkpoint, observe_reads
from cgimg.http_image_trace import ImageResultError
from cgimg.http_managed_schema import CREDENTIAL_FIELDS
from cgimg.http_quota_preflight import preflight_last_image, read_binding_proof
from cgimg.http_sqlite_worker import SqliteTransportWork
from cgimg.http_turn_failure import check_empty_turn
from cgimg.http_upstream_transport import _safe_json, classify, install_hooks
from cgimg.http_upstream_errors import UpstreamHTTPError, transport_code

Issue = managed.UpstreamIssue
logging.getLogger("chatgpt2api").disabled = True


def _new_backend(access_token, work):
    import cgimg._vendor_path  # noqa: F401
    from services.openai_backend_api import OpenAIBackendAPI
    # Account lookup only supplies optional transport hints. It must never select,
    # refresh, or fall back to another account for managed work.
    backend = OpenAIBackendAPI(access_token=access_token)
    if isinstance(work, SqliteTransportWork):
        # A prompt or a recent timestamp cannot bind a conversation to this attempt.
        backend.find_conversation_by_prompt = lambda *_args, **_kwargs: ""
        return install_hooks(backend, work, sqlite_worker=True)
    return install_hooks(backend, work)


def refresh_if_due(work):
    sqlite = isinstance(work, SqliteTransportWork)
    row, _ = work.account() if sqlite else managed.snapshot(work)
    token = row["access_token"]
    expiry = tokens._jwt_exp(token)
    if not expiry or expiry - time.time() > tokens._ACCESS_TOKEN_REFRESH_SKEW:
        return token
    timeout = 60
    if sqlite:
        from cgimg.http_sqlite_refresh import ordinary_refresh_identity
        from cgimg.http_sqlite_refresh_proof import remaining_refresh_time

        if managed.M not in row and ordinary_refresh_identity(row) is None:
            return token
        reservation = work.begin_refresh(token)
        refresh_token = reservation.refresh_token
        timeout = min(timeout, remaining_refresh_time(work, reservation))

    def report(issue):
        if sqlite:
            work.record_issue(issue, rejected_submit=False)
        else:
            managed.record_issue(work, issue)

    diag.enter(work, "refresh")
    try:
        response = tokens.requests.post(
            tokens._TOKEN_URL,
            headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded",
                     "User-Agent": tokens._UA},
            data={"grant_type": "refresh_token", "refresh_token": refresh_token if sqlite else row["refresh_token"],
                  "client_id": tokens._CLIENT_ID}, timeout=timeout, allow_redirects=False)
    except Exception as exc:
        code = transport_code(exc, "upstream_transport_error") if work.purpose == "generate" else "upstream_timeout"
        diag.capture(work, exc, code=code)
        issue = Issue("transient", "refresh", "web_oauth_refresh", code)
        report(issue)
        raise issue from None
    data = _safe_json(response, reject_duplicates=sqlite)
    issue = classify(response.status_code, data, "refresh", "web_oauth_refresh",
                     response.headers.get("Retry-After"))
    if issue:
        diag.capture(work, issue, code=issue.code, status=issue.status)
        if (sqlite and managed.M in row and issue.kind == "auth_invalid"
                and data.keys().isdisjoint(CREDENTIAL_FIELDS)):
            work.reject_refresh(issue)
        else:
            report(issue)
        raise issue
    if response.status_code != 200 or not managed.nonblank(data.get("access_token")):
        code = "upstream_http_error" if response.status_code != 200 else "upstream_response_invalid"
        if work.purpose != "generate":
            code = "invalid_client"
        issue = Issue("integration_error", "refresh", "web_oauth_refresh", code, response.status_code)
        diag.capture(work, issue, code=code, status=issue.status)
        report(issue)
        raise issue
    if sqlite:
        from cgimg.http_sqlite_refresh_proof import read_refresh_identity

        proof = read_refresh_identity(work, reservation, data["access_token"])
        work.complete_refresh(data, proof)
    else:
        managed.rotate(work, data)
    return data["access_token"]


def inspect(work):
    row, m = managed.snapshot(work)
    token = m["pending"]["access_token"] if work.purpose == "validate" else refresh_if_due(work)
    expected_identity = {"email": m["pending"]["expected_email"] if work.purpose == "validate" else m["email"],
                         "user_id": m["web_user_id"], "workspace_id": m["workspace_id"]}
    backend = _new_backend(token, work)
    try:
        return read_binding_proof(backend, expected_identity)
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
    from services.openai_backend_api import ImageContentPolicyError, ImagePollTimeoutError, ImageStreamHardTimeoutError
    token = refresh_if_due(work)
    diag.enter(work, "prepare")
    backend = _new_backend(token, work)
    polled = False
    observe_reads(backend, work)
    terminal_result = None
    polled_conversation = None
    deadline = getattr(work, "deadline", None)
    poll = backend._poll_image_results

    def poll_result(conversation_id, timeout_secs=120.0, *args, **kwargs):
        nonlocal polled, polled_conversation, terminal_result
        polled = True
        if terminal_result is not None:
            return [], []
        polled_conversation = conversation_id
        checkpoint(work)
        if deadline is not None and isinstance(conversation_id, str) and re.fullmatch(r"[A-Za-z0-9_-]+", conversation_id):
            work.result_poll = (
                f"https://chatgpt.com/backend-api/conversation/{conversation_id}",
                min(deadline, time.monotonic() + timeout_secs),
            )
        try:
            files, sediments = poll(conversation_id, timeout_secs, *args, **kwargs)
            checkpoint(work, accepted=len(files) + len(sediments))
            return files, sediments
        except ImagePollTimeoutError as exc:
            # The resolver can wrap arbitrary task errors as policy exceptions.
            checkpoint(work, accepted=0, timeout_with_task_error=bool(getattr(exc, "task_error", None)))
            raise
        except ImageResultError as exc:
            # Preserve the terminal result even if the text fallback catches it.
            terminal_result = exc
            if exc.reason == "content_policy_violation":
                checkpoint(work, policy_match=True)
                # The vendor only stops retrying for its own terminal types.
                raise ImageContentPolicyError("Image request blocked by upstream moderation.", conversation_id) from exc
            if exc.reason == "image_result_missing":
                checkpoint(work, tool_failure=True)
            if exc.reason == "image_upstream_turn_error":
                # The vendor retries arbitrary exceptions even after a terminal
                # result. Unwrap its stop signal before timeout handling below.
                raise ImagePollTimeoutError("Image turn ended.", conversation_id) from exc
            return [], []
        finally:
            polled_conversation = None
            work.result_poll = None

    def check_poll_policy(document):
        conversation_id = getattr(work, "stream_conversation_id", None)
        message_id = getattr(work, "submitted_message_id", None)
        if conversation_id and message_id and isinstance(document, dict):
            if (conversation_id != polled_conversation
                    or any(document[key] != conversation_id for key in ("id", "conversation_id") if key in document)):
                work.pending_turn_error = None
                return ""
            if "current_node" in document:
                evidence = getattr(work, "upstream_evidence", {})
                refusal = poll_turn_error(document, conversation_id, message_id,
                                          output_format=getattr(work, "image_format", "png"),
                                          check_quota=evidence.get("saw_done") and not evidence.get("saw_image_ref"))
                if refusal:
                    checkpoint(work, refusal_seen=True)
                else:
                    check_empty_turn(work, document, conversation_id)
                return refusal
        # Keep explicit moderation for older responses without a turn graph.
        work.pending_turn_error = None
        return poll_policy_error(document)

    backend._poll_image_results = poll_result
    backend._find_content_policy_error_in_conversation = check_poll_policy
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
        try:
            preflight_last_image(work, backend)
            for output in conversation.stream_image_outputs(backend, request):
                last_output = output
                last_id = output.conversation_id or last_id
                success |= output.kind == "result"
                yield output
            if not success and terminal_result is not None:
                raise terminal_result
            if not success and not polled and deadline is not None:
                recovered = recover_image_result(work, backend, last_output)
                if recovered is not None:
                    success = True
                    yield recovered
        except ImageContentPolicyError as exc:
            if terminal_result is None or terminal_result.reason != "content_policy_violation":
                raise
            last_id = last_id or exc.conversation_id
            raise terminal_result from None
        except ImageStreamHardTimeoutError:
            if not success and not polled and deadline is not None:
                recovered = recover_image_result(work, backend, last_output,
                                                 after_stream_timeout=True, model=request.model)
                if recovered is not None:
                    success = True
                    last_id = recovered.conversation_id
                    yield recovered
                    return
            raise
        except ImagePollTimeoutError as exc:
            last_id = last_id or exc.conversation_id
            if terminal_result is not None:
                raise terminal_result from None
            if not success and deadline is not None and not getattr(exc, "task_error", None) and exc.conversation_id:
                recovered = recover_image_result(work, backend, last_output,
                                                 timed_out_conversation=exc.conversation_id, model=request.model)
                if recovered is not None:
                    success = True
                    yield recovered
                    return
            diag.capture(work, exc, stage="poll", code="upstream_timeout", terminal_reason="result_poll_timeout")
            raise
    except ImageResultError as exc:
        stage = "poll" if polled or diag.current_stage(work) == "poll" else "stream"
        diag.capture(work, exc, stage=stage, code="no_image", terminal_reason=exc.reason)
        raise
    except Exception as exc:
        last_id = last_id or str(getattr(exc, "conversation_id", "") or "")
        status = exc.status_code if isinstance(exc, UpstreamHTTPError) else None
        stage = None
        if isinstance(exc, ImageStreamHardTimeoutError):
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
