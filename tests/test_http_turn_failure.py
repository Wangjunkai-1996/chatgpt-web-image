"""Reproduce terminal and superseded turns using synthetic, isolated documents."""
import json
from types import SimpleNamespace

import pytest

import cgimg._vendor_path  # noqa: F401
from cgimg import http_diagnostics as diag
from cgimg.http_error_archive import ImageCase, bind_case
from cgimg.http_error_report import report
from cgimg.http_event_log import image_event_log
from cgimg.http_image_evidence import safe_poll
from cgimg.http_image_trace import ImageResultError, observe_conversation
from cgimg.http_poll_trace import observe_reads
from cgimg.http_turn_failure import check_empty_turn


def _submission():
    work = SimpleNamespace(purpose="generate", submitted_message_id="private-user",
                           stream_conversation_id="private-id", upstream_evidence={"saw_done": True})
    reply = {"author": {"role": "assistant"}, "channel": "commentary", "end_turn": True,
             "status": "finished_successfully", "metadata": {"is_error": True}}
    doc = {"current_node": "private-leaf", "mapping": {
        "private-user": {"message": {"author": {"role": "user"}, "content": "private-prompt"}},
        "private-leaf": {"parent": "private-user", "message": reply}}}
    return work, reply, doc


@pytest.mark.parametrize("change", [
    {"metadata": {"is_error": True, "is_visually_hidden_from_conversation": True}},
    {"metadata": {"is_error": True, "async_task_type": "image_gen"}},
    {"channel": "analysis"}, {"recipient": "image_gen.text2im"}, {"content": {"content_type": "code"}},
    {"end_turn": False}, {"end_turn": None}, {"status": "in_progress"}, {"metadata": {"is_error": 1}},
    {"author": {"role": "tool"}}, {"author": {"role": "user"}},
    {"content": {"content_type": "multimodal_text", "parts": [
        {"content_type": "image_asset_pointer", "asset_pointer": "sediment://private-file"}]}},
])
def test_ambiguous_snapshot_breaks_confirmation(change):
    work, reply, doc = _submission()
    check_empty_turn(work, doc, "private-id")
    assert work.pending_turn_error
    reply.update(change)
    for _ in range(2):
        check_empty_turn(work, doc, "private-id")
        assert work.pending_turn_error is None


@pytest.mark.parametrize("output_format", ["png", "gif"])
def test_nested_reference_only_defers_gif_terminal_error(output_format):
    work, reply, doc = _submission()
    work.image_format = output_format
    reply["content"] = {"content_type": "multimodal_text", "parts": [
        {"content_type": "image_asset_pointer", "image_asset_pointer": {"asset_pointer": "sediment://private-file"}}]}
    check_empty_turn(work, doc, "private-id")
    if output_format == "gif":
        check_empty_turn(work, doc, "private-id")
        assert work.poll_evidence["turn_check"] == "image_seen"
        assert work.pending_turn_error is None
    else:
        with pytest.raises(ImageResultError) as error:
            check_empty_turn(work, doc, "private-id")
        assert error.value.reason == "image_upstream_turn_error"


@pytest.mark.parametrize("barrier", ["wrong_conversation", "wrong_turn", "read_failure", "stream", "image"])
def test_reconfirmation_requires_consecutive_matching_reads(barrier):
    work, reply, doc = _submission()
    check_empty_turn(work, doc, "private-id")
    if barrier == "read_failure":
        def fail(_):
            raise TimeoutError
        backend = SimpleNamespace(_get_conversation=fail)
        observe_reads(backend, work)
        with pytest.raises(TimeoutError):
            backend._get_conversation("private-id")
    else:
        if barrier == "wrong_turn":
            doc["mapping"]["private-leaf"]["parent"] = "other"
        elif barrier == "stream":
            work.upstream_evidence["saw_done"] = False
        elif barrier == "image":
            work.poll_evidence = {"turn_image_seen": True}
        check_empty_turn(work, doc, "other" if barrier == "wrong_conversation" else "private-id")
    assert work.pending_turn_error is None


def test_confirmed_error_survives_worker_channel_and_case_report(tmp_path):
    work, reply, doc = _submission()
    reply.update(content="private-notice 可能违反内容政策", error={"type": "server_error", "code": "private-code"})
    backend = SimpleNamespace(_get_conversation=lambda _: doc)
    observe_reads(backend, work)
    parent = SimpleNamespace(purpose="generate")
    case = ImageCase()
    with image_event_log(str(tmp_path)), bind_case(case), diag.channel(parent):
        work.diagnostic_fd = parent.diagnostic_fd
        with pytest.raises(ImageResultError) as error:
            for _ in range(2):
                check_empty_turn(work, backend._get_conversation("private-id"), "private-id")
        reason = error.value.reason
        diag.capture(work, error.value, stage="poll", code="no_image", terminal_reason=reason)
        assert diag.result_error(parent).reason == "image_upstream_turn_error"
        diag.failure({}, "no_image", parent)
    data = report(tmp_path, case_id=case.id)
    assert "private-" not in json.dumps(data) + (tmp_path / "errors.jsonl").read_text()
    diagnosis = data["diagnosis"]
    assert diagnosis["reason"] == reason
    assert "server_error" in diagnosis["conclusion"] and "未匹配已知拒绝规则" in diagnosis["conclusion"]
    poll = diagnosis["failures"][0]["poll"]
    assert poll["turn_check"] == "confirmed" and poll["turn_code"] == "other"
    assert poll["notice_hint"] == "policy" and len(poll["notice_fingerprint"]) == 16
    assert "policy_match" not in poll and poll["reads"] == 2
    assert safe_poll({key: "private-value" for key in poll}) == {}


def test_stream_only_error_details_survive_confirmed_turn_archive(tmp_path):
    from services.protocol.conversation import iter_conversation_payloads

    work, reply, doc = _submission()
    reply["content"] = "private-unclassified-notice"
    error_event = {"conversation_id": "private-id", "v": {"message": {
        "author": {"role": "assistant"},
        "metadata": {"is_error": True, "error": {"code": "internal_error", "type": "server_error",
                                               "message": "private-stream-message"}},
    }}}
    conversation = SimpleNamespace(
        conversation_events=lambda _: iter_conversation_payloads(iter([json.dumps(error_event), "[DONE]"])))
    backend = SimpleNamespace(_get_conversation=lambda _: doc)
    observe_reads(backend, work)
    parent = SimpleNamespace(purpose="generate")
    case = ImageCase()
    with image_event_log(str(tmp_path)), bind_case(case), diag.channel(parent):
        work.diagnostic_fd = parent.diagnostic_fd
        with observe_conversation(conversation, work):
            list(conversation.conversation_events(backend))
        with pytest.raises(ImageResultError) as error:
            for _ in range(2):
                check_empty_turn(work, backend._get_conversation("private-id"), "private-id")
        diag.capture(work, error.value, stage="poll", code="no_image", terminal_reason=error.value.reason)
        diag.failure({}, "no_image", parent)
    diagnosis = report(tmp_path, case_id=case.id)["diagnosis"]
    failure = diagnosis["failures"][0]
    assert diagnosis["reason"] == "image_upstream_turn_error"
    assert "turn_code" not in failure["poll"]
    assert failure["upstream"]["stream_error_code"] == "internal_error"
    assert failure["upstream"]["stream_error_type"] == "server_error"
    assert "private-" not in (tmp_path / "errors.jsonl").read_text()
