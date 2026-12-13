"""Observe existing managed image reads without changing their results or issuing requests."""
from contextlib import suppress
import time

from cgimg import http_diagnostics as diag
from cgimg.http_image_evidence import CHANGE_LIMIT, safe_change, safe_poll
from cgimg.http_image_poll import _active_turn, _asset_pointers, explicit_policy_block
from cgimg.http_turn_evidence import TURN_VALUES, turn_evidence
from cgimg.http_upstream_errors import transport_code


def _record_change(work, source, fields):
    row = safe_change(source, fields)
    if not row:
        return
    poll = work.poll_evidence
    now = poll["elapsed_ms"]
    changes = poll.setdefault("changes", [])
    # Task and turn reads alternate. Compare against the last sample of the same kind.
    previous = work.last_poll_change.get(source)
    if previous and len(previous) == len(row) + 3 and row.items() <= previous.items():
        previous.update(last_ms=now, count=previous["count"] + 1)
        return
    row.update(at_ms=now, last_ms=now, count=1)
    changes.append(row)
    work.last_poll_change[source] = row
    if len(changes) > CHANGE_LIMIT:
        # Pin the first observed error and keep the latest changes.
        first = changes[0]
        error = any(first.get(key) for key in ("read_error", "turn_error_seen", "task_error_seen",
                                              "policy_match", "refusal_seen", "tool_failure", "timeout_with_task_error"))
        removed = changes.pop(1 if error or first.get("recovery") in ("no_url", "no_bytes", "late") else 0)
        if work.last_poll_change.get(removed["source"]) is removed:
            del work.last_poll_change[removed["source"]]
        poll["dropped_changes"] = poll.get("dropped_changes", 0) + 1


def checkpoint(work, *, source=None, **fields):
    # A diagnostic failure must not mask a successful read or the original exception.
    with suppress(Exception):
        if not hasattr(work, "poll_evidence"):
            work.poll_evidence = {}
            work.poll_started = time.monotonic()
            work.last_poll_change = {}
        elapsed = time.monotonic() - work.poll_started
        work.poll_evidence.update(safe_poll(fields), elapsed_ms=max(0, round(elapsed * 1000)))
        _record_change(work, source or ("recovery" if "recovery" in fields else "poll"), fields)
        diag.checkpoint_poll(work)


def _increment(work, key):
    return getattr(work, "poll_evidence", {}).get(key, 0) + 1


def _read_error(work, source, exc):
    with suppress(Exception):
        status = getattr(exc, "status_code", None) or getattr(exc, "status", None)
        if status is None:
            status = getattr(getattr(exc, "response", None), "status_code", None)
        fallback = "upstream_http_error" if type(status) is int and 400 <= status <= 599 else "unknown"
        code = transport_code(exc, fallback)
        if source == "task":
            checkpoint(work, source=source, read_error=code, http_status=status, task="read_error",
                       task_read_errors=_increment(work, "task_read_errors"))
        else:
            checkpoint(work, source=source, read_error=code, http_status=status, read_errors=_increment(work, "read_errors"))
            if getattr(work, "image_recovery_deadline", None):
                checkpoint(work, recovery="read_error")


def _task_summary(work, tasks, conversation_id):
    # A conversation can span several submissions. Keep hints separate from turn evidence.
    result = {"task": "empty", "task_reads": _increment(work, "task_reads")}
    if not isinstance(tasks, list) or not tasks:
        return result
    result["task"] = "unmatched"
    if not conversation_id or conversation_id != getattr(work, "stream_conversation_id", None):
        return result
    count = 0
    for task in tasks:
        if not isinstance(task, dict) or conversation_id not in (
                task.get("conversation_id"), task.get("original_conversation_id")):
            continue
        count += 1
        message = task.get("image_gen_message")
        if not isinstance(message, dict):
            message = {}
        status = task.get("status", message.get("status"))
        result["task"] = "multiple" if count > 1 else safe_poll({"status": status}).get("status", "other")
        metadata = message.get("metadata")
        if (status in ("failed", "error", "cancelled")
                or isinstance(metadata, dict) and metadata.get("is_error") is True):
            result["task_error_seen"] = True
        if any(_asset_pointers(message, getattr(work, "image_format", "png"))):
            result["task_image_seen"] = True
    return result


def _document_summary(work, document, conversation_id):
    message_id = getattr(work, "submitted_message_id", None)
    if not message_id or not getattr(work, "stream_conversation_id", None):
        return {"turn": "missing_ids"}
    if not isinstance(document, dict) or not isinstance(document.get("mapping"), dict):
        return {"turn": "missing_graph"}
    if (conversation_id != work.stream_conversation_id or any(
            document[k] != conversation_id for k in ("id", "conversation_id") if k in document)):
        return {"turn": "wrong_conversation"}
    nodes = _active_turn(document, conversation_id, message_id)
    if not nodes:
        return {"turn": "unmatched"}
    reply = nodes[document["current_node"]]["message"]
    result = {"turn": "matched", "matched_reads": _increment(work, "matched_reads"),
              "role": reply["author"].get("role"), "status": reply.get("status"),
              "channel": reply.get("channel"), "end_turn": reply.get("end_turn")}
    metadata = reply.get("metadata")
    if isinstance(metadata, dict):
        result.update(is_error=metadata.get("is_error"), hidden=metadata.get("is_visually_hidden_from_conversation"))
        if result["role"] == "assistant" and result["is_error"] is True and not result["hidden"]:
            result.update(turn_evidence(reply, nodes[message_id]["message"]))
    candidates = 0
    for node in nodes.values():
        message = node["message"]
        if message["author"].get("role") not in ("assistant", "tool"):
            continue
        candidates += sum(1 for _ in _asset_pointers(message, getattr(work, "image_format", "png")))
        meta = message.get("metadata")
        if explicit_policy_block(message) or explicit_policy_block(meta):
            result["policy_match"] = True
        if (message.get("status") != "in_progress" and
                (message.get("status") in ("failed", "error", "cancelled")
                 or isinstance(meta, dict) and meta.get("is_error") is True)):
            result["turn_error_seen"] = True
    if candidates:
        result["turn_image_seen"] = True
    result["candidates"] = candidates
    return result


def observe_reads(backend, work):
    """The backend is private to one worker. Never change exceptions on the observed path."""
    get_document = getattr(backend, "_get_conversation", None)
    get_tasks = getattr(backend, "_query_backend_tasks", None)

    def tasks(*args, **kwargs):
        try:
            items = get_tasks(*args, **kwargs)
        except Exception as exc:
            _read_error(work, "task", exc)
            raise
        with suppress(Exception):
            conversation_id = args[0] if args else kwargs.get("conversation_id")
            checkpoint(work, source="task", **_task_summary(work, items, conversation_id))
        return items

    def document(conversation_id):
        try:
            value = get_document(conversation_id)
        except Exception as exc:
            work.pending_turn_error = None
            _read_error(work, "turn", exc)
            raise
        with suppress(Exception):
            # Last-read attributes must not leak into a later, unrelated or incomplete document.
            for key in ("role", "channel", "status", "is_error", "hidden", "end_turn", "candidates",
                        *TURN_VALUES, "notice_fingerprint", "turn_check"):
                getattr(work, "poll_evidence", {}).pop(key, None)
            checkpoint(work, source="turn", reads=_increment(work, "reads"),
                       **_document_summary(work, value, conversation_id))
        return value

    if callable(get_tasks):
        backend._query_backend_tasks = tasks
    if callable(get_document):
        backend._get_conversation = document
