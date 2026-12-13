"""Reconfirm an unclassified terminal assistant error on the next normal read."""
from cgimg.http_image_poll import _active_turn, _asset_pointers, _image_tool
from cgimg.http_image_trace import ImageResultError
from cgimg.http_poll_trace import checkpoint


def _keep_polling(work, reply, nodes):
    from services.protocol.conversation import is_visible_assistant_message

    if reply.get("end_turn") is not True or reply.get("status") not in (
            "finished_successfully", "failed", "error", "cancelled"):
        return "nonterminal"
    # A terminal notice may use commentary. Retain all other visibility checks.
    visible = {**reply, "channel": None} if reply.get("channel") == "commentary" else reply
    if not is_visible_assistant_message(visible):
        return "not_visible"
    content = reply.get("content")
    if _image_tool(reply) or (isinstance(content, dict)
                              and content.get("content_type") not in (None, "text", "multimodal_text")):
        return "tool_input"
    stream = getattr(work, "upstream_evidence", {})
    if not stream.get("saw_done") or stream.get("stream_error") or stream.get("moderation_blocked"):
        return "stream_unverified"
    # Task hints can veto an early stop, never prove a failure by themselves.
    poll = getattr(work, "poll_evidence", {})
    if stream.get("saw_image_ref") or poll.get("task_image_seen") or poll.get("turn_image_seen"):
        return "image_seen"
    if poll.get("task") in ("pending", "queued", "running", "in_progress", "multiple", "read_error", "other"):
        return "pending_work"
    for node in nodes.values():
        message = node["message"]
        if message["author"].get("role") not in ("assistant", "tool"):
            continue
        if any(_asset_pointers(message, getattr(work, "image_format", "png"))):
            return "image_seen"
        if message.get("status") in ("pending", "queued", "running", "in_progress"):
            return "pending_work"
    return None


def check_empty_turn(work, document, conversation_id):
    """Run only after checking for output and specific policy, quota and tool errors."""
    previous = getattr(work, "pending_turn_error", None)
    work.pending_turn_error = None
    if not conversation_id or conversation_id != getattr(work, "stream_conversation_id", None):
        return
    message_id = getattr(work, "submitted_message_id", None)
    nodes = _active_turn(document, conversation_id, message_id)
    if not nodes:
        return
    leaf = document["current_node"]
    reply = nodes[leaf]["message"]
    metadata = reply.get("metadata")
    if (reply["author"].get("role") != "assistant" or not isinstance(metadata, dict)
            or metadata.get("is_error") is not True):
        return
    if reason := _keep_polling(work, reply, nodes):
        checkpoint(work, turn_check=reason)
        return
    # Keep upstream identifiers only in this worker, never in the error archive.
    identity = (conversation_id, message_id, leaf, reply.get("channel"), reply["status"])
    if previous != identity:
        work.pending_turn_error = identity
        checkpoint(work, turn_check="confirming")
        return
    checkpoint(work, turn_check="confirmed", accepted=0)
    raise ImageResultError("image_upstream_turn_error")
