"""Replay only synthetic diagnostic evidence; no upstream traffic."""
import json
from types import SimpleNamespace

import pytest

from cgimg import http_diagnostics as diag, http_poll_trace
from cgimg.http_event_log import image_event_log, retain_image_event
from cgimg.http_image_evidence import attribution, safe_poll
from cgimg.http_poll_trace import observe_reads


def timeout(poll):
    return attribution({"stage": "poll", "code": "upstream_timeout", "terminal_reason": "result_poll_timeout",
                        "poll": poll})


def test_task_hints_survive_later_reads_and_never_prove_moderation(tmp_path, caplog, monkeypatch):
    monkeypatch.setenv("CGIMG_SOURCE_REVISION", "a" * 40)
    work = SimpleNamespace(purpose="generate", submitted_message_id="private-user",
                           stream_conversation_id="private-id")
    message = {"author": {"role": "assistant"}, "metadata": {"is_error": True},
               "content": {"content_type": "multimodal_text", "parts": ["private-text", {
                   "content_type": "image_asset_pointer", "asset_pointer": "sediment://private-file"}]}}
    task = {"conversation_id": "private-id", "image_gen_message": message, "status": "private-status"}
    replies = iter([[dict(task, conversation_id="other")], [task], []])
    document = {"current_node": "private-user", "mapping": {
        "private-user": {"message": {"author": {"role": "user"}}},
        "sibling": {"message": message}}}
    backend = SimpleNamespace(_query_backend_tasks=lambda **kw: next(replies), _get_conversation=lambda _: document)
    observe_reads(backend, work)
    with image_event_log(str(tmp_path)), diag.channel(work):
        backend._query_backend_tasks(conversation_id="private-id")
        assert work.poll_evidence["task"] == "unmatched" and "task_error_seen" not in work.poll_evidence
        assert backend._query_backend_tasks(conversation_id="private-id")[0] is task
        assert backend._query_backend_tasks(conversation_id="private-id") == []
        assert backend._get_conversation("private-id") is document
        diag.capture(work, TimeoutError("private-error"), stage="poll", code="upstream_timeout",
                     terminal_reason="result_poll_timeout")
        diagnostic, _ = diag.failure({}, "worker_failed", work)
    line = (tmp_path / "events.jsonl").read_text()
    assert "private-" not in line + caplog.text
    record = json.loads(line)
    assert record["id"] == diagnostic["id"]
    assert record["revision"] == "a" * 40
    poll = record["poll"]
    assert poll["task"] == "empty" and poll["task_reads"] == 3
    assert poll["task_error_seen"] and poll["task_image_seen"]
    assert [row.get("task") for row in poll["changes"] if row["source"] == "task"] == [
        "unmatched", "other", "empty",
    ]
    assert "turn_error_seen" not in poll and poll["candidates"] == 0
    assert record["attribution"] == "poll_no_terminal_result"


@pytest.mark.parametrize("output_format", ["png", "gif"])
def test_nested_reference_only_contributes_to_gif_evidence(output_format):
    work = SimpleNamespace(submitted_message_id="u", stream_conversation_id="c", image_format=output_format)
    message = {"author": {"role": "tool"}, "content": {"content_type": "multimodal_text", "parts": [
        {"content_type": "image_asset_pointer", "image_asset_pointer": {"asset_pointer": "sediment://private-file"}}]}}
    tasks = [{"conversation_id": "c", "image_gen_message": message}]
    doc = {"current_node": "r", "mapping": {"u": {"message": {"author": {"role": "user"}}},
                                            "r": {"parent": "u", "message": message}}}
    backend = SimpleNamespace(_query_backend_tasks=lambda _: tasks, _get_conversation=lambda _: doc)
    observe_reads(backend, work)
    backend._query_backend_tasks("c")
    backend._get_conversation("c")
    seen = output_format == "gif"
    assert work.poll_evidence.get("task_image_seen", False) is seen
    assert work.poll_evidence.get("turn_image_seen", False) is seen
    assert work.poll_evidence["candidates"] == int(seen)


def test_failed_reads_keep_original_exception_and_count_separately(monkeypatch):
    work = SimpleNamespace()
    error = TimeoutError("private")

    def fail(*args, **kwargs):
        raise error

    def broken_diagnostics(_):
        raise OSError("no space")

    monkeypatch.setattr(diag, "checkpoint_poll", broken_diagnostics)
    successful = SimpleNamespace(_get_conversation=lambda _: {})
    observe_reads(successful, SimpleNamespace())
    assert successful._get_conversation("private") == {}
    backend = SimpleNamespace(_query_backend_tasks=fail, _get_conversation=fail)
    observe_reads(backend, work)
    for call in (backend._query_backend_tasks, backend._get_conversation):
        with pytest.raises(TimeoutError) as info:
            call("private")
        assert info.value is error
    assert work.poll_evidence["task_read_errors"] == work.poll_evidence["read_errors"] == 1
    assert [(row["source"], row["read_error"]) for row in work.poll_evidence["changes"]] == [
        ("task", "upstream_timeout"), ("turn", "upstream_timeout"),
    ]
    assert timeout(work.poll_evidence) == "poll_read_failed"


def test_only_current_turn_contributes_and_last_status_is_not_stale():
    work = SimpleNamespace(submitted_message_id="u", stream_conversation_id="c")
    nodes = {"u": {"message": {"author": {"role": "user"}}},
             "r": {"parent": "u", "message": {"author": {"role": "assistant"}, "channel": "commentary",
                                              "status": "in_progress", "metadata": {"is_error": True}}}}
    doc = {"current_node": "r", "mapping": nodes}
    backend = SimpleNamespace(_get_conversation=lambda _: doc)
    observe_reads(backend, work)
    backend._get_conversation("c")
    assert timeout(work.poll_evidence) == "poll_last_seen_in_progress"
    nodes["r"]["message"]["status"] = "finished_successfully"
    backend._get_conversation("c")
    assert timeout(work.poll_evidence) == "poll_unclassified_turn_error"
    backend._get_conversation("other")
    assert work.poll_evidence["turn"] == "wrong_conversation"
    assert "status" not in work.poll_evidence and "channel" not in work.poll_evidence
    assert work.poll_evidence["matched_reads"] == 2


def test_archived_poll_distinguishes_branch_error_from_successful_leaf(tmp_path):
    work = SimpleNamespace(purpose="generate", submitted_message_id="u", stream_conversation_id="c")
    failed_tool = {
        "author": {"role": "tool", "name": "image_gen.text2im"},
        "status": "failed",
        "metadata": {"is_visually_hidden_from_conversation": True,
                     "error": {"code": "server_error", "type": "private-tool-type"}},
        "content": {"content_type": "text", "parts": ["private-tool-error"]},
    }
    doc = {"current_node": "leaf", "mapping": {
        "u": {"message": {"author": {"role": "user"}}},
        "tool": {"parent": "u", "message": failed_tool},
        "leaf": {"parent": "tool", "message": {
            "author": {"role": "assistant"}, "channel": "final",
            "status": "finished_successfully", "end_turn": True,
        }},
    }}
    backend = SimpleNamespace(_get_conversation=lambda _: doc)
    observe_reads(backend, work)
    with image_event_log(str(tmp_path)), diag.channel(work):
        assert backend._get_conversation("c") is doc
        diag.capture(work, TimeoutError(), stage="poll", code="upstream_timeout", terminal_reason="result_poll_timeout")
        diag.failure({}, "worker_failed", work)
    line = (tmp_path / "events.jsonl").read_text()
    assert "private-tool-" not in line
    status = json.loads(line)["poll"]
    expected = {"branch_error_role": "tool", "branch_error_status": "failed",
                "branch_error_image_tool": True, "branch_error_hidden": True,
                "branch_error_code": "server_error", "branch_error_type": "other"}
    assert expected.items() <= status.items()
    change = status["changes"][0]
    assert {key: expected[key] for key in ("branch_error_role", "branch_error_status", "branch_error_code",
                                          "branch_error_type")}.items() <= change.items()
    for fields in (status, change):
        assert fields["role"] == "assistant" and fields["status"] == "finished_successfully"
        assert fields["turn_error_seen"] and "is_error" not in fields
    assert timeout(status) == "poll_unclassified_turn_error"
    # Moving the current reply off the failed branch clears last-read details.
    doc["mapping"]["leaf"]["parent"] = "u"
    backend._get_conversation("c")
    assert expected.keys().isdisjoint(work.poll_evidence)
    assert expected.keys().isdisjoint(work.poll_evidence["changes"][-1])


def test_poll_tracks_tool_and_reference_progress_without_recording_identifiers():
    work = SimpleNamespace(submitted_message_id="private-user", stream_conversation_id="private-conversation")

    def content(*references):
        return {"content_type": "multimodal_text", "parts": [
            {"content_type": "image_asset_pointer", "asset_pointer": "sediment://private-" + value}
            for value in references
        ]}

    def node(role, parent, **fields):
        return {"parent": parent, "message": {"author": {"role": role}, **fields}}

    doc = {"current_node": "private-leaf", "mapping": {
        "private-user": node("user", None, content=content("user-ref")),
        "private-call": node("assistant", "private-user", recipient="image_gen.text2im", status="finished_successfully"),
        "private-reply": node("assistant", "private-call", metadata={"async_task_type": "image_gen"},
                              status="in_progress"),
        "private-leaf": node("assistant", "private-reply", status="finished_successfully", end_turn=True),
        "private-off-path": node("tool", "private-user", content=content("previous-ref")),
    }}
    backend = SimpleNamespace(_get_conversation=lambda _: doc, _cgimg_reference_ids=("private-upload-ref",))
    observe_reads(backend, work)
    backend._get_conversation("private-conversation")
    summary = work.poll_evidence
    assert summary["image_tool_calls"] == summary["image_tool_replies"] == 1
    assert summary["turn_pending"] is True and summary["image_tool_status"] == "in_progress"
    assert summary["turn_input_refs"] == 1 and summary["candidates"] == summary["turn_output_refs"] == 0
    reply = doc["mapping"]["private-reply"]["message"]
    reply["content"] = content("user-ref", "upload-ref", "previous-ref", "output-ref", "output-ref")
    backend._get_conversation("private-conversation")
    assert summary["turn_excluded_refs"] == 3 and summary["turn_unfinished_refs"] == 1
    assert summary["turn_output_refs"] == 0
    reply["status"] = "finished_successfully"
    backend._get_conversation("private-conversation")
    assert summary["turn_pending"] is False and summary["image_tool_status"] == "finished_successfully"
    assert summary["turn_excluded_refs"] == 3 and summary["turn_unfinished_refs"] == 0
    assert summary["turn_output_refs"] == 1
    assert "private-" not in json.dumps(safe_poll(summary))
    backend._get_conversation("other")
    assert summary["turn"] == "wrong_conversation" and "turn_output_refs" not in summary


def test_retention_revalidates_nested_fields_and_preserves_partial_reason(tmp_path):
    with image_event_log(str(tmp_path)):
        retain_image_event({"event": "image_worker_failure", "id": "private", "revision": "private",
                            "poll": {"turn": "private", "reads": True, "channel": ["private"], "end_turn": True},
                            "upstream": {"saw_done": "private", "prompt": "private"}})
        retain_image_event({"event": "image_request_admission", "stop_reason": "result_poll_timeout"})
        retain_image_event({"event": "image_admission_reselection", "retry_attempts": 2,
                            "rejected": {"private": 3, "auth_invalid": 1, "quota_zero": 1}})
    text = (tmp_path / "events.jsonl").read_text()
    failure, admission, attempts = map(json.loads, text.splitlines())
    assert "private" not in text and failure["poll"] == {"end_turn": True}
    assert admission["stop_reason"] == "result_poll_timeout"
    assert attempts["rejected"] == {"auth_invalid": 1, "quota_zero": 1}
    assert safe_poll({"task_reads": -1, "status": {}, "turn": "private"}) == {}
    assert safe_poll({"turn_pending": "true", "image_tool_replies": True, "branch_error_code": "private-code",
                      "branch_error_type": "private-type", "image_tool_status": "private-status",
                      "turn_input_refs": -1, "turn_output_refs": "private-id"}) == {}


def test_changes_compress_alternating_reads_and_pin_first_error(monkeypatch):
    clock = [40.0]
    monkeypatch.setattr(http_poll_trace, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    work = SimpleNamespace(stream_conversation_id="c", submitted_message_id="u")
    failure = RuntimeError("private response")
    failure.status_code = 503

    def tasks(**kwargs):
        if clock[0] == 42:
            raise failure
        return []

    doc = {"current_node": "u", "mapping": {"u": {"message": {"author": {"role": "user"}}}}}
    backend = SimpleNamespace(_query_backend_tasks=tasks, _get_conversation=lambda _: doc)
    observe_reads(backend, work)
    for i in range(2):
        backend._query_backend_tasks(conversation_id="c")
        backend._get_conversation("c")
        clock[0] += 1
    poll = work.poll_evidence
    assert [row["source"] for row in poll["changes"]] == ["task", "turn"]
    assert all((row["at_ms"], row["last_ms"], row["count"]) == (0, 1000, 2) for row in poll["changes"])
    with pytest.raises(RuntimeError) as caught:
        backend._query_backend_tasks(conversation_id="c")
    assert caught.value is failure
    clock[0] = 42.5
    backend._query_backend_tasks(conversation_id="c")
    for i in range(12):
        clock[0] += 1
        http_poll_trace.checkpoint(work, recovery="reading" if i % 2 == 0 else "no_output")
    snapshot = safe_poll(poll)
    assert len(snapshot["changes"]) == 8 and snapshot["dropped_changes"] == 8
    first, last = snapshot["changes"][0], snapshot["changes"][-1]
    assert first["at_ms"] == 2000 and first["http_status"] == 503
    assert first["source"] == "task" and first["read_error"] == "upstream_http_error"
    assert last["at_ms"] == 14500 and last["recovery"] == "no_output"
    clock[0] += 1
    http_poll_trace.checkpoint(work, source="task", task="read_error", read_error="upstream_http_error", http_status=503)
    assert poll["changes"][-1]["at_ms"] == 15500 and poll["changes"][0]["count"] == 1
    assert timeout(snapshot) == "poll_no_terminal_result"


def test_changes_revalidated_including_nested_fields_and_types():
    row = {"source": "task", "task": "pending", "at_ms": 0, "last_ms": 3, "count": 2}
    unsafe = {**row, "policy_match": True, "read_error": "private", "http_status": "private",
              "conversation_id": "private", "reply": "private", "changes": [row]}
    assert safe_poll({"changes": [unsafe, {"source": "private"}, dict(row, count=True),
                                  dict(row, last_ms=-1), dict(row, source="turn")]}) == {"changes": [row]}


def test_max_poll_snapshot_fits_its_diagnostic_slot():
    from cgimg import http_image_evidence as evidence

    maximum = 99_999_999
    values = {key: max(options, key=len) for key, options in evidence._VALUES.items()}
    values.update(dict.fromkeys(evidence._FLAGS, True))
    values.update(dict.fromkeys(evidence._COUNTS, maximum))
    values["notice_fingerprint"] = "f" * 16
    row = dict(values, source="turn", read_error="upstream_response_invalid", http_status=599,
               at_ms=maximum, last_ms=maximum, count=maximum)
    values["changes"] = [row] * evidence.CHANGE_LIMIT
    snapshot = safe_poll(values)
    assert len(snapshot["changes"]) == evidence.CHANGE_LIMIT
    assert len(json.dumps(snapshot, separators=(",", ":")).encode("ascii") + b"\n") <= diag._POLL_BYTES
