"""Recognize image task failures in managed conversation polls."""
import re


# Match a complete affirmative reply. The same words can otherwise occur inside
# a drawing instruction, a quotation, a conditional, or a progress update.
_POLICY_REFUSAL = re.compile(
    r"(?:content[_ -]policy[_ -]violation|moderation[_ -]blocked)"
    r"|(?:(?:(?:this|the|your) (?:image generation )?request|it) (?:is |was |has been )?)?"
    r"(?:blocked|rejected|refused|denied) (?:by|due to) (?:our |the )?(?:content policy|moderation)"
    r"|(?:this|the|your) (?:image generation )?request (?:violates|violated|did not follow) "
    r"(?:our |the )?(?:content polic(?:y|ies)|safety guidelines)"
    r"|(?:此|该|这个|这项|你的|您的)(?:图片生成)?请求(?:违反|不符合)(?:了)?(?:我们(?:的)?|平台(?:的)?)?(?:内容政策|安全政策)"
    r"|(?:此|该|这个|这项)?请求(?:已被|被)(?:内容审核|安全系统)(?:拦截|拒绝|屏蔽)", re.IGNORECASE,
)
_DIRECT_REFUSAL = re.compile(
    r"(?:(?:sorry|i['’]m sorry)[,，]\s*)?(?:i|we) (?:cannot|can['’]t|(?:am|are) unable to) "
    r"(?:help with|assist with|fulfill?|comply with|generate|create) "
    r"(?:(?:this|that|your) (?:request|image|content)|that)"
    r"|(?:(?:很抱歉|抱歉|对不起)[，,]\s*)?我(?:们)?(?:不能|无法)"
    r"(?:帮助(?:你)?(?:生成|创建|制作)?|为你(?:生成|创建|制作)|生成|创建|满足|协助)"
    r"(?:这|那|该|此)(?:个|项|张|种|类|样的)?(?:请求|内容|图像|图片)", re.IGNORECASE,
)


def _reply_parts(message):
    if message.get("recipient") not in (None, "all", "assistant"):
        return ()
    content = message.get("content")
    if isinstance(content, str):
        return (content,)
    if not isinstance(content, dict) or content.get("content_type") not in (None, "text"):
        return ()
    parts = content.get("parts", [])
    if not isinstance(parts, list):
        return ()
    return [part for part in [*parts, content.get("text")] if isinstance(part, str)]


def poll_policy_error(document):
    from services.openai_backend_api import ImageTaskError

    failed = False
    for node in (document.get("mapping") or {}).values():
        message = (node or {}).get("message") or {}
        author = message.get("author") or {}
        if str(author.get("role") or "").strip().lower() not in ("assistant", "tool"):
            continue
        metadata = message.get("metadata")
        status = message.get("status")
        image_tool = (message.get("recipient") in ("image_gen", "image_gen.text2im")
                      or author.get("name") in ("image_gen", "image_gen.text2im")
                      or (isinstance(metadata, dict) and metadata.get("async_task_type") == "image_gen"))
        for envelope in (message, metadata):
            if not isinstance(envelope, dict):
                continue
            moderation = envelope.get("moderation_response")
            error = envelope.get("error")
            if ((isinstance(moderation, dict) and moderation.get("blocked") is True)
                    or (isinstance(error, dict) and "content_policy_violation" in (error.get("code"), error.get("type")))):
                return "Image request blocked by upstream moderation."
            if image_tool and status != "in_progress" and (error or envelope.get("is_error") is True):
                failed = True
        if image_tool and status in ("failed", "error"):
            failed = True
        if status == "in_progress":
            continue
        for part in _reply_parts(message):
            reply = part.strip().rstrip(".!。！").strip()
            if _POLICY_REFUSAL.fullmatch(reply) or _DIRECT_REFUSAL.fullmatch(reply):
                return part.strip()[:500]
    # Check every message for authoritative moderation before reporting a tool
    # failure. Do not copy prompts or raw tool errors into the exception.
    if failed:
        raise ImageTaskError("Image tool reported a failure.", document.get("conversation_id") or "")
    return ""
