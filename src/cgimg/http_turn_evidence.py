"""Redacted evidence for a matched image turn. Never use text hints to settle a request."""
import hashlib
import re
import unicodedata

from cgimg.http_image_poll import (
    _asset_pointers, _image_tool, _is_recovery_output_message, _output_pointers,
    _reference_exclusions, _reply_parts, explicit_policy_block,
)
from cgimg.http_managed_schema import OBSERVATION_CODES

POLL_STATUSES = ("pending", "queued", "running", "in_progress", "finished_successfully", "completed",
                 "failed", "error", "cancelled", "other")
TURN_DETAIL_COUNTS = ("image_tool_calls", "image_tool_replies", "turn_input_refs", "turn_excluded_refs",
                      "turn_unfinished_refs", "turn_output_refs")
TURN_DETAIL_STATUS = ("image_tool_status", "turn_pending")
BRANCH_ERROR_FIELDS = ("branch_error_role", "branch_error_status", "branch_error_image_tool",
                       "branch_error_hidden", "branch_error_code", "branch_error_type")

_ERROR_VALUES = OBSERVATION_CODES | {
    "content_policy_violation", "moderation_blocked", "safety_violation", "invalid_request_error",
    "rate_limit_exceeded", "rate_limit_error", "insufficient_quota", "server_error", "internal_error",
    "internal_server_error", "service_unavailable", "overloaded_error", "timeout", "image_generation_failed",
    "other",
}
_HINTS = {
    "policy": r"内容政策|安全政策|内容审核|安全准则|content polic(?:y|ies)|safety guidelines|moderation",
    "quota": r"额度|配额|次数已用完|quota|image generation limit",
    "rate_limit": r"限流|过于频繁|太频繁|rate[ -]limit|too many requests|too quickly",
    "busy": r"繁忙|过载|暂时不可用|busy|overloaded|high demand|temporarily unavailable",
    "timeout": r"超时|timed? out|timeout",
}
TURN_VALUES = {
    "turn_code": _ERROR_VALUES,
    "turn_type": _ERROR_VALUES,
    "notice_hint": (*_HINTS, "empty", "echo", "unknown"),
}


def valid_notice_fingerprint(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[a-f0-9]{16}", value))


def _text(message):
    parts = _reply_parts(message, (None, "text", "multimodal_text"))
    return "".join(parts)[:8000]


def _notice(text, user_message):
    text = " ".join(text[:8000].casefold().split())
    if not text:
        return {"notice_hint": "empty"}
    prompt = "".join(_text(user_message).casefold().split())
    compact = text.replace(" ", "")
    if compact in prompt or (len(prompt) >= 8 and prompt in compact):
        return {"notice_hint": "echo"}
    hint = next((name for name, pattern in _HINTS.items() if re.search(pattern, text)), "unknown")
    # Hash only character classes and layout, never raw replies or identifiers.
    # Different notices with the same shape can group together.
    shape = "".join(unicodedata.category(char) for char in re.sub(r"\d+", "0", text))
    digest = hashlib.sha256((hint + shape).encode("ascii")).hexdigest()[:16]
    return {"notice_hint": hint, "notice_fingerprint": digest}


def turn_evidence(reply, user_message=None, *, codes_only=False):
    """Extract only fixed symbols and a lossy notice signature from the current reply."""
    result = {}
    text = "" if codes_only else _text(reply)
    for envelope in (reply, reply.get("metadata")):
        if not isinstance(envelope, dict):
            continue
        error = envelope.get("error")
        if isinstance(error, str):
            error = {"code": error} if error in _ERROR_VALUES else {"code": "other", "message": error}
        if not isinstance(error, dict):
            error = {}
        for field in ("code", "type"):
            value = error.get(field, envelope.get("error_" + field))
            if value is not None:
                key = "turn_" + field
                if result.get(key, "other") == "other":
                    result[key] = value if isinstance(value, str) and value in _ERROR_VALUES else "other"
        if not codes_only and not text.strip():
            message = error.get("message", envelope.get("error_message"))
            if isinstance(message, str):
                text = message[:8000]
    return result if codes_only else {**result, **_notice(text, user_message or {})}


def image_turn_details(backend, document, nodes, leaf, message_id, output_format):
    result = dict.fromkeys(TURN_DETAIL_COUNTS, 0)
    result["turn_pending"] = False
    result["turn_input_refs"] = sum(1 for _ in _asset_pointers(nodes[message_id]["message"], output_format))
    candidates = 0
    output_refs = set()
    excluded_refs = set()
    unfinished_refs = set()
    excluded = None
    for node_id, node in nodes.items():
        message = node["message"]
        role = message["author"].get("role")
        if role not in ("assistant", "tool"):
            continue
        pointers = tuple(_asset_pointers(message, output_format))
        candidates += len(pointers)
        meta = message.get("metadata")
        status = message.get("status")
        pending = status in ("pending", "queued", "running", "in_progress")
        image_tool = _image_tool(message)
        result["turn_pending"] |= pending
        if image_tool:
            call = role == "assistant" and message.get("recipient") in ("image_gen", "image_gen.text2im")
            result["image_tool_calls" if call else "image_tool_replies"] += 1
            result.setdefault("image_tool_status", status if status in POLL_STATUSES else "other")
        if pointers and _is_recovery_output_message(message) and (pending or status in (None, "finished_successfully")):
            if excluded is None:
                excluded = _reference_exclusions(backend, document, nodes, message_id, output_format)
            for scheme, identifier in pointers if pending else _output_pointers(message, output_format):
                if identifier in excluded:
                    excluded_refs.add((scheme, identifier))
                elif pending:
                    unfinished_refs.add((scheme, identifier))
                else:
                    output_refs.add((scheme, identifier))
        if any(explicit_policy_block(item, allow_moderation_code=status != "in_progress") for item in (message, meta)):
            result["policy_match"] = True
        if (status != "in_progress" and
                (status in ("failed", "error", "cancelled")
                 or isinstance(meta, dict) and meta.get("is_error") is True)):
            result["turn_error_seen"] = True
            # The traversal starts at the leaf. Keep the nearest preceding error separately.
            if node_id != leaf and "branch_error_role" not in result:
                result.update(branch_error_role=role, branch_error_status=status,
                              branch_error_image_tool=image_tool)
                codes = turn_evidence(message, codes_only=True)
                for field in ("code", "type"):
                    if key := codes.get("turn_" + field):
                        result["branch_error_" + field] = key
                if isinstance(meta, dict):
                    result["branch_error_hidden"] = meta.get("is_visually_hidden_from_conversation")
    if candidates:
        result["turn_image_seen"] = True
    result["candidates"] = candidates
    result["turn_excluded_refs"] = len(excluded_refs)
    result["turn_unfinished_refs"] = len(unfinished_refs - output_refs)
    result["turn_output_refs"] = len(output_refs)
    return result
