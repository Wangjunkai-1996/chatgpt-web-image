"""Private hints for a matched error reply. Never use text hints to settle a request."""
import hashlib
import re
import unicodedata

from cgimg.http_image_poll import _reply_parts
from cgimg.http_managed_schema import OBSERVATION_CODES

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


def turn_evidence(reply, user_message):
    """Extract only fixed symbols and a lossy notice signature from the current reply."""
    result = {}
    text = _text(reply)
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
        message = error.get("message", envelope.get("error_message"))
        if not text.strip() and isinstance(message, str):
            text = message[:8000]
    return {**result, **_notice(text, user_message)}
