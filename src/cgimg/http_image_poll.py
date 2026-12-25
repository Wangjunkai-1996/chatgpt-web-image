"""Recognize image task failures in managed conversation polls."""
import re

from cgimg.http_image_trace import ImageResultError, is_image_quota_reply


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
_IMAGE_POLICY_NOTICE_ZH = (
    "非常抱歉，生成的图片可能违反了我们的内容政策。如果你认为此判断有误，请重试或修改提示语。"
)


def is_policy_refusal(text):
    if not isinstance(text, str):
        return False
    reply = text.strip().rstrip(".!。！").strip()
    return bool(_POLICY_REFUSAL.fullmatch(reply) or _DIRECT_REFUSAL.fullmatch(reply))


def _reply_parts(message, types):
    if message.get("recipient") not in (None, "all", "assistant"):
        return ()
    content = message.get("content")
    if isinstance(content, str):
        return (content,)
    if not isinstance(content, dict) or content.get("content_type") not in types:
        return ()
    parts = content.get("parts", [])
    if not isinstance(parts, list):
        return ()
    return [part for part in [*parts, content.get("text")] if isinstance(part, str)]


def _image_tool(message):
    metadata = message.get("metadata")
    return (message.get("recipient") in ("image_gen", "image_gen.text2im")
            or message["author"].get("name") in ("image_gen", "image_gen.text2im")
            or (isinstance(metadata, dict) and metadata.get("async_task_type") == "image_gen"))


def explicit_policy_block(envelope, *, allow_moderation_code=False):
    if not isinstance(envelope, dict):
        return False
    moderation = envelope.get("moderation_response")
    error = envelope.get("error")
    codes = ("content_policy_violation", "moderation_blocked") if allow_moderation_code else ("content_policy_violation",)
    return ((isinstance(moderation, dict) and moderation.get("blocked") is True)
            or (isinstance(error, dict) and any(error.get(key) in codes for key in ("code", "type"))))


def poll_policy_error(document, *, exact_turn=False):
    failed = False
    refusal = ""
    types = (None, "text", "multimodal_text") if exact_turn else (None, "text")
    for node in (document.get("mapping") or {}).values():
        message = (node or {}).get("message") or {}
        author = message.get("author") or {}
        role = str(author.get("role") or "").strip().lower()
        if role not in ("assistant", "tool"):
            continue
        metadata = message.get("metadata")
        status = message.get("status")
        image_tool = exact_turn and _image_tool(message)
        for envelope in (message, metadata):
            if not isinstance(envelope, dict):
                continue
            error = envelope.get("error")
            if explicit_policy_block(envelope, allow_moderation_code=exact_turn and status != "in_progress"):
                if exact_turn:
                    raise ImageResultError("content_policy_violation")
                return "Image request blocked by upstream moderation."
            if image_tool and status != "in_progress" and (error or envelope.get("is_error") is True):
                failed = True
        if image_tool and status in ("failed", "error", "cancelled"):
            failed = True
        if status == "in_progress":
            continue
        for part in _reply_parts(message, types):
            if not refusal and is_policy_refusal(part):
                refusal = part.strip()[:500]
                if not exact_turn:
                    return refusal
    # Check every message for authoritative moderation before reporting a tool
    # failure. Do not copy prompts or raw tool errors into the exception.
    if failed and not refusal:
        raise ImageResultError("image_result_missing")
    return refusal


def _active_turn(document, conversation_id, message_id):
    """Walk back from the active leaf to the exact user message submitted over HTTP."""
    if (not isinstance(document, dict) or not isinstance(conversation_id, str) or not conversation_id
            or any(document[key] != conversation_id for key in ("id", "conversation_id") if key in document)):
        return {}
    mapping = document.get("mapping")
    current = document.get("current_node")
    nodes = {}
    if not isinstance(mapping, dict) or not isinstance(message_id, str) or not message_id:
        return {}
    while isinstance(current, str) and current and current not in nodes:
        node = mapping.get(current)
        if not isinstance(node, dict) or node.get("id", current) != current:
            break
        message = node.get("message")
        if (not isinstance(message, dict) or message.get("id", current) != current
                or not isinstance(message.get("author"), dict)):
            break
        nodes[current] = node
        if message["author"].get("role") == "user":
            return nodes if current == message_id else {}
        if current == message_id:
            break
        current = node.get("parent")
    return {}


def _asset_pointers(message, output_format="png"):
    """Include input and incomplete references for exclusions and turn diagnostics."""
    nested = output_format == "gif"
    content = message.get("content")
    if not isinstance(content, dict) or content.get("content_type") != "multimodal_text":
        return
    parts = content.get("parts")
    if not isinstance(parts, list):
        return
    for part in parts:
        if not isinstance(part, dict) or part.get("content_type") != "image_asset_pointer":
            continue
        inner = part.get("image_asset_pointer")
        assets = (part, inner) if nested and isinstance(inner, dict) else (part,)
        for asset in assets:
            pointer = asset.get("asset_pointer")
            if isinstance(pointer, str):
                value = pointer.strip() if nested else pointer
                match = re.fullmatch(r"(file-service|sediment)://([A-Za-z0-9_-]+)", value)
                if match:
                    yield match.groups()


def _output_pointers(message, output_format):
    if output_format != "gif":
        yield from _asset_pointers(message)
        return
    from cgimg.http_web_gif import gif_asset_ids

    files, sediments = gif_asset_ids(message)
    yield from (("file-service", identifier) for identifier in files)
    yield from (("sediment", identifier) for identifier in sediments)


def _image_quota_denied(document, nodes, message_id, output_format):
    from services.protocol.conversation import is_visible_assistant_message

    reply = nodes[document["current_node"]]["message"]
    if (reply.get("status") != "finished_successfully" or reply.get("end_turn") is False
            or not is_visible_assistant_message(reply)):
        return False
    notice = "".join(_reply_parts(reply, ("text",))).strip()
    if not is_image_quota_reply(notice):
        return False
    user = nodes[message_id]["message"]
    prompt = "".join(_reply_parts(user, (None, "text", "multimodal_text")))
    if "".join(notice.split()) in "".join(prompt.split()):
        return False
    # A same-turn tool or image reference can still produce a result.
    replies = (node["message"] for key, node in nodes.items() if key != message_id)
    return not any(_image_tool(message) or any(_asset_pointers(message, output_format)) for message in replies)


def poll_turn_error(document, conversation_id, message_id, *, check_quota=True, output_format="png"):
    """Interpret terminal evidence only on the original submission's active turn."""
    nodes = _active_turn(document, conversation_id, message_id)
    return _turn_error(document, nodes, message_id, output_format, check_quota=check_quota) if nodes else ""


def _turn_error(document, nodes, message_id, output_format, *, check_quota=True):
    from services.protocol.conversation import is_visible_assistant_message

    # This upstream notice has no moderation code. Require the terminal assistant
    # error on the submitted turn and rule out echoing the user's own text.
    reply = nodes[document["current_node"]]["message"]
    metadata = reply.get("metadata")
    if (reply.get("status") == "finished_successfully" and reply.get("end_turn") is not False
            and isinstance(metadata, dict) and metadata.get("is_error") is True):
        notice = "".join(_reply_parts(reply, (None, "text", "multimodal_text"))).strip()
        prompt = "".join(_reply_parts(nodes[message_id]["message"], (None, "text", "multimodal_text")))
        if notice == _IMAGE_POLICY_NOTICE_ZH and notice not in prompt:
            # The web backend can send this exact terminal notice on commentary.
            if reply.get("channel") == "commentary" and reply.get("end_turn") is True:
                reply = {**reply, "channel": None}
            if is_visible_assistant_message(reply):
                raise ImageResultError("content_policy_violation")

    refusal = poll_policy_error({"mapping": nodes}, exact_turn=True)
    if not refusal and check_quota and _image_quota_denied(document, nodes, message_id, output_format):
        raise ImageResultError("upstream_quota_exhausted")
    return refusal


def _reference_exclusions(backend, document, nodes, message_id, output_format):
    excluded = {"file_upload", *getattr(backend, "_cgimg_reference_ids", ())}
    # A pointer already displayed on another turn/branch can be echoed back by a tool.
    for key, node in document["mapping"].items():
        if key == message_id or key not in nodes:
            message = node.get("message") if isinstance(node, dict) else None
            if isinstance(message, dict):
                excluded.update(identifier for _, identifier in _asset_pointers(message, output_format))
    return excluded


def _is_recovery_output_message(message):
    role = message["author"].get("role")
    metadata = message.get("metadata")
    # An assistant describing a reference or invoking a tool is not an output.
    return (message.get("recipient") in (None, "all", "assistant") and
            (role == "tool" or role == "assistant" and
             isinstance(metadata, dict) and metadata.get("async_task_type") == "image_gen"))


def recovery_image_ids(backend, document, conversation_id, message_id, *, output_format="png",
                       require_finished_tool=False):
    """Find a final output on this submission's active turn during bounded recovery."""
    from services.openai_backend_api import ImageContentPolicyError

    nodes = _active_turn(document, conversation_id, message_id)
    if not nodes:
        return [], []
    refusal = _turn_error(document, nodes, message_id, output_format)
    if refusal:
        raise ImageContentPolicyError(refusal, conversation_id)

    excluded = _reference_exclusions(backend, document, nodes, message_id, output_format)
    files, sediments = [], []
    for node in nodes.values():
        message = node["message"]
        if message.get("status") not in (None, "finished_successfully") or not _is_recovery_output_message(message):
            continue
        if require_finished_tool and (message.get("status") != "finished_successfully" or not _image_tool(message)):
            continue
        for scheme, identifier in _output_pointers(message, output_format):
            target = files if scheme == "file-service" else sediments
            if identifier not in excluded and identifier not in target:
                target.append(identifier)
    return files, sediments
