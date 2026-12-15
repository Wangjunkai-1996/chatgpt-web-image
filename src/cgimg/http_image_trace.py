"""Redacted web conversation observations and request correlation for image failures."""
from contextlib import contextmanager
import re
import time

from cgimg.http_result_errors import RESULT_ERRORS

REQUEST_ID_HEADER = "X-KKai-Image-Request-Id"
REQUEST_ID_ENV = "CGIMG_SUB2API_REQUEST_ID"
WORKER_DEADLINE_ENV = "CGIMG_WORKER_DEADLINE"
_UUID = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}", re.I | re.ASCII)
RESULT_ERROR_CODES = {reason: spec.code for reason, spec in RESULT_ERRORS.items()}
_STREAM_ERROR_FIELDS = ("stream_error", "stream_error_code", "stream_error_type")
_IMAGE_QUOTA_REPLY = re.compile(
    r"你的套餐目前额度不足，暂时无法创建图像，不过\s*"
    r"(?:今天|明天|后天)?\s*[0-9]{1,2}:[0-9]{2}\s*后\s*会有更多额度可用。"
)
_LOCAL_FILE_REPLY = re.compile(
    r"(?:当前|目前|我).{0,8}(?:无法|不能).{0,12}(?:访问|读取|操作|写入).{0,20}(?:桌面|本机|本地|电脑)"
    r"|请(?:把|将).{0,72}(?:脚本|项目文件).{0,38}(?:上传|发到|发给|提供)"
    r"|请(?:上传|提供|发给我).{0,48}(?:脚本|项目文件)"
    r"|\b(?:I|we) (?:can['’]t|cannot|don['’]t have access to) (?:directly )?"
    r"(?:(?:access|read|write to) )?(?:your |the )?(?:computer|desktop|local files?)\b"
    r"|\bplease (?:upload|provide|attach|share) (?:the |your )?(?:project files?|script)\b",
    re.I,
)


class ImageResultError(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__("Image worker returned no image")


def request_id(value):
    if isinstance(value, str) and len(value) == 36 and _UUID.fullmatch(value):
        return value.lower()
    return None


@contextmanager
def observe_conversation(conversation, work):
    if getattr(work, "purpose", None) != "generate":
        yield
        return

    from cgimg import http_diagnostics as diag
    from cgimg.http_turn_evidence import turn_evidence
    from services.openai_backend_api import ImageStreamHardTimeoutError

    original = conversation.conversation_events

    def observed(backend, *args, **kwargs):
        # An isolated worker owns this hook. If the legacy pool tries again,
        # keep the observations of its most recent conversation.
        evidence = work.upstream_evidence = {"saw_event": False, "saw_done": False,
                                             "moderation_blocked": False, "saw_conversation": False,
                                             "saw_image_ref": False}
        work.stream_conversation_id = None
        had_stream = (getattr(work, "stream_read_started", None) is not None
                      or getattr(work, "upstream_submit_trace_id", None) is not None)
        work.stream_read_started = None
        work.upstream_submit_trace_id = None
        if had_stream:
            diag.checkpoint_stream(work)
        last_checkpoint_ms = 0

        def elapsed_ms():
            return max(0, round((time.monotonic() - work.stream_read_started) * 1000))

        def complete(state):
            if evidence.get("stream_state") == "reading":
                evidence.update(stream_state=state, stream_elapsed_ms=elapsed_ms())
                diag.checkpoint_stream(work)

        def record_error_fields(frame):
            fields = turn_evidence(frame, codes_only=True)
            if frame.get("type") == "error" and "turn_code" not in fields:
                fields.update(turn_evidence({"error_code": frame.get("code")}, codes_only=True))
            for field, value in fields.items():
                key = field.replace("turn_", "stream_error_", 1)
                if evidence.get(key, "other") == "other":
                    evidence[key] = value

        def record_event(event):
            nonlocal last_checkpoint_ms
            done = event.get("done") is True
            had_ref = evidence["saw_image_ref"]
            previous_error = tuple(evidence.get(key) for key in _STREAM_ERROR_FIELDS)
            evidence["saw_event"] |= not done
            evidence["saw_done"] |= done
            evidence["moderation_blocked"] |= event.get("blocked") is True
            evidence["saw_conversation"] |= bool(event.get("conversation_id"))
            # The normalized ID can come from a text search. Early accounting
            # requires an explicit ID on this submission's structured stream.
            raw = event.get("raw")
            if isinstance(raw, dict):
                value = raw.get("v")
                for frame in (raw, value):
                    if not isinstance(frame, dict):
                        continue
                    if frame.get("type") == "error" or frame.get("error"):
                        evidence["stream_error"] = True
                        record_error_fields(frame)
                    message = frame.get("message")
                    if not isinstance(message, dict):
                        continue
                    author, metadata = message.get("author"), message.get("metadata")
                    if (isinstance(author, dict) and author.get("role") in ("assistant", "tool")
                            and isinstance(metadata, dict) and metadata.get("is_error") is True):
                        record_error_fields(message)
                nested_id = value.get("conversation_id") if isinstance(value, dict) else None
                for identifier in (raw.get("conversation_id"), nested_id):
                    if isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", identifier):
                        previous = work.stream_conversation_id
                        work.stream_conversation_id = identifier if previous in (None, identifier) else ""
            if type(event.get("tool_invoked")) is bool:
                evidence["tool_invoked"] = evidence.get("tool_invoked", False) or event["tool_invoked"]
            if event.get("turn_use_case") == "image gen":
                evidence["image_turn"] = True
            if not evidence["saw_image_ref"]:
                excluded = getattr(backend, "_cgimg_reference_ids", ())
                evidence["saw_image_ref"] = any(item != "file_upload" and item not in excluded
                                                for field in ("file_ids", "sediment_ids")
                                                for item in event.get(field, ()))
            if work.stream_read_started is None:
                return
            elapsed = elapsed_ms()
            new_ref = evidence["saw_image_ref"] and not had_ref
            if new_ref:
                evidence["first_ref_ms"] = elapsed
            if done:
                complete("done")
                return
            evidence["stream_events"] += 1
            evidence.setdefault("first_event_ms", elapsed)
            evidence["last_event_ms"] = evidence["stream_elapsed_ms"] = elapsed
            new_error = previous_error != tuple(evidence.get(key) for key in _STREAM_ERROR_FIELDS)
            if new_error or new_ref or evidence["stream_events"] == 1 or elapsed - last_checkpoint_ms >= 1000:
                diag.checkpoint_stream(work)
                last_checkpoint_ms = elapsed

        try:
            for event in original(backend, *args, **kwargs):
                record_event(event)
                yield event
        except ImageStreamHardTimeoutError:
            complete("hard_timeout")
            raise
        except Exception:
            complete("read_error")
            raise
        else:
            complete("eof")
        finally:
            complete("stopped")

    conversation.conversation_events = observed
    try:
        yield
    finally:
        conversation.conversation_events = original


def needs_local_file(evidence, reply):
    # A tool signal keeps the outcome ambiguous even if the reply mentions local files.
    return (
        isinstance(reply, str) and evidence.get("saw_done")
        and not any(evidence.get(key) for key in (
            "tool_invoked", "saw_image_ref", "image_turn", "moderation_blocked", "stream_error",
        ))
        and bool(_LOCAL_FILE_REPLY.search(reply[:8000]))
    )


def is_image_quota_reply(reply):
    return isinstance(reply, str) and len(reply) <= 200 and bool(_IMAGE_QUOTA_REPLY.fullmatch(reply.strip()))


def no_image_reason(work, *, saw_message, saw_result, reply=None):
    evidence = getattr(work, "upstream_evidence", {})
    if evidence.get("moderation_blocked"):
        return "moderation_blocked"
    if saw_result:
        return "missing_image_data"
    if evidence and not evidence["saw_done"]:
        return "incomplete_stream" if evidence["saw_event"] else "empty_stream"
    if needs_local_file(evidence, reply):
        return "local_file_required"
    if any(evidence.get(key) for key in ("tool_invoked", "image_turn", "saw_image_ref")):
        return "image_result_missing"
    if saw_message and evidence.get("saw_done"):
        return "text_only_response"
    return "completed_without_image" if evidence.get("saw_done") else "no_image"
