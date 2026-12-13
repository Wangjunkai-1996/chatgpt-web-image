"""The managed HTTP poller keeps image input, output and refusal evidence distinct."""
import base64
import json
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from cgimg import http_image_recovery as recovery
from cgimg import http_generate as adapter, http_managed as managed, http_managed_usage as usage, http_upstream as upstream
from cgimg.http_api import ImageEditRequest, ImageRequest
from cgimg.http_image_poll import recovery_image_ids
from cgimg.http_image_trace import ImageResultError
from services.config import config
from tests.test_http_web_models import PREPARE, SUBMIT, Response, backend, generation_work, image_result


PROGRESS_TEXT = {
    "policy_booklet": "I'm drawing the cover of an insurance policy booklet.",
    "processing": "尚无法生成低分辨率版本，原图将在校色结束后交付。",
    "negated_en": "Your request was not blocked by content policy. The image is processing.",
    "negated_zh": "这个请求没有违反内容政策，图像仍在处理。",
    "conditional": "If a request is blocked by content policy, a notice appears.",
    "quotation": 'Add the caption "Blocked by content policy." to the pamphlet.',
}
POLICY_NOTICE_ZH = "非常抱歉，生成的图片可能违反了我们的内容政策。如果你认为此判断有误，请重试或修改提示语。"


@pytest.mark.parametrize("outcome", [
    "generation", "edit", "refused", "tool_error", "late_tool_error", "wrong_branch_tool",
    "unnamed_tool_error",
    "sse_blocked", "timeout", "task_error_timeout",
    "busy", "busy_finished", "busy_timeout", "busy_and_refused", "mixed_text", "busy_error",
    "direct_refusal", "structured_block", "structured_block_code", "structured_block_type",
    "structured_other_branch", "structured_output", "structured_in_progress",
    "edit_rewritten", "intermediate_error", "busy_partial", *PROGRESS_TEXT,
    "policy_zh", "policy_zh_fallback", "policy_zh_commentary", "policy_zh_unmarked", "policy_zh_in_progress",
    "policy_zh_quoted", "policy_zh_other_branch", "policy_zh_commentary_hidden", "policy_zh_commentary_open",
    "terminal", "terminal_fallback", "terminal_late_image", "terminal_changed", "terminal_active_task",
])
def test_managed_poll_distinguishes_tool_input_from_refusal(monkeypatch, tmp_path, backend, outcome):
    from services import openai_backend_api as vendor

    confirmed_policy = outcome in {"policy_zh", "policy_zh_fallback", "policy_zh_commentary"}
    structured_policy = outcome in {"structured_block", "structured_block_code", "structured_block_type"}
    confirmed_error = outcome in {"terminal", "terminal_fallback", "terminal_changed"}
    prompt = "Draw an insurance policy booklet"
    if outcome == "policy_zh_quoted":
        prompt += f' with the text "{POLICY_NOTICE_ZH}"'
    work = generation_work(tmp_path, monkeypatch)
    encoded = image_result().data[0]["b64_json"]
    monkeypatch.setattr(upstream, "_new_backend", lambda _, lease: upstream.install_hooks(backend, lease))
    events = [
        b'data: {"conversation_id":"one-conversation","type":"server_ste_metadata","metadata":{"turn_use_case":"image gen","tool_invoked":true}}',
    ]
    if outcome == "sse_blocked":
        events.append(b'data: {"type":"moderation","moderation_response":{"blocked":true}}')
    monkeypatch.setattr(Response, "iter_lines", lambda _: iter([*events, b'data: [DONE]']))
    monkeypatch.setattr(adapter.conversation, "_get_detailed_error_from_tasks", lambda *_a, **_kw: "")
    monkeypatch.setitem(config.data, "image_poll_initial_wait_secs", 0)
    monkeypatch.setitem(config.data, "image_check_before_hit_enabled", False)
    monkeypatch.setitem(config.data, "image_settle_enabled", False)
    now = [0.0]

    def advance(seconds):
        now[0] += seconds

    clock = SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[0], sleep=advance)
    monkeypatch.setattr(vendor, "time", clock)
    if confirmed_policy or outcome.startswith("terminal"):
        monkeypatch.setattr(adapter.conversation, "time", clock)
        monkeypatch.setitem(config.data, "image_poll_initial_wait_secs", 10)
        monkeypatch.setitem(config.data, "image_poll_interval_secs", 10)
    if outcome in {"policy_zh_fallback", "terminal_fallback"}:
        backend.resolve_conversation_image_urls = lambda *_a, **_kw: []
    if outcome == "late_tool_error":
        work.deadline = 10.0
        monkeypatch.setattr(upstream, "time", clock)
        monkeypatch.setattr(recovery, "time", clock)
        monkeypatch.setitem(config.data, "image_poll_timeout_secs", 2)
        monkeypatch.setitem(config.data, "image_poll_interval_secs", 1)
    args = {"author": {"role": "assistant"}, "recipient": "image_gen.text2im",
            "content": {"content_type": "code", "text": json.dumps({"prompt": prompt, "n": 1})}}
    if outcome == "tool_error":
        args["metadata"] = {"is_error": True}
    if outcome == "edit_rewritten":
        args["content"]["text"] = json.dumps({"prompt": "Draw a content policy booklet with typography"})
        args["metadata"] = {"message_type": "next"}
    if outcome == "intermediate_error":
        args.update(status="in_progress", metadata={"is_error": True})
    refusal = {"author": {"role": "assistant"}, "content": {"parts": ["Blocked by content policy."]}}
    busy = {"author": {"role": "assistant"}, "content": {"content_type": "text", "parts": ["服务暂时繁忙，无法生成预览"]}}
    if outcome == "busy_finished":
        busy["status"] = "finished_successfully"
    if outcome == "busy_partial":
        busy.update(status="in_progress", content={"parts": ["I cannot generate this image"]})
    if outcome == "busy_error":
        busy["metadata"] = {"is_error": True}
    if outcome == "mixed_text":
        busy["content"]["parts"].append("Blocked by content policy.")
    if outcome in PROGRESS_TEXT:
        busy["content"]["parts"] = [PROGRESS_TEXT[outcome]]
    if outcome == "direct_refusal":
        refusal["content"]["parts"] = ["抱歉，我无法为你生成这类图片。"]
    if outcome.startswith("structured_"):
        refusal["content"]["parts"] = []
        key = "type" if outcome == "structured_block_type" else "code"
        refusal["metadata"] = {"error": {key: ("content_policy_violation" if outcome == "structured_block"
                                              else "moderation_blocked")}}
        if outcome == "structured_in_progress":
            refusal["status"] = "in_progress"
    if outcome.startswith("policy_zh"):
        refusal.update(
            recipient="all", channel="commentary" if outcome.startswith("policy_zh_commentary") else "final",
            end_turn=outcome != "policy_zh_commentary_open",
            status="in_progress" if outcome == "policy_zh_in_progress" else "finished_successfully",
            metadata={"is_error": outcome != "policy_zh_unmarked"},
            content={"content_type": "text", "parts": [POLICY_NOTICE_ZH]},
        )
        if outcome == "policy_zh_commentary_hidden":
            refusal["metadata"]["is_visually_hidden_from_conversation"] = True
    final = {"author": {"role": "tool"}, "content": {"parts": [
        {"asset_pointer": "sediment://completed-image"}]}}
    polls = []
    poll_times = []

    def poll(conversation_id):
        polls.append(conversation_id)
        poll_times.append(now[0])
        user_id = work.submitted_message_id
        mapping = {user_id: {"message": {"author": {"role": "user"},
                                         "content": {"content_type": "text", "parts": [prompt]}}}}
        parent = user_id

        def append(node, message):
            nonlocal parent
            mapping[node] = {"parent": parent, "message": message}
            parent = node

        append("args", args)
        if outcome.startswith("terminal") and (confirmed_error or len(polls) == 1 or outcome == "terminal_active_task"):
            leaf = "superseded" if outcome == "terminal_changed" and len(polls) == 1 else "error"
            append(leaf, {"author": {"role": "assistant"}, "recipient": "all", "channel": "commentary",
                          "status": "finished_successfully", "end_turn": True,
                          "metadata": {"is_error": True, "error": {"code": "private-code", "type": "server_error"}},
                          "content": {"content_type": "text", "parts": ["private-notice 可能涉及内容政策"]}})
        if outcome.startswith("busy") or outcome == "mixed_text" or outcome in PROGRESS_TEXT:
            append("service", busy)
        if outcome == "unnamed_tool_error":
            append("failed", {"author": {"role": "tool"}, "status": "failed"})
        if outcome == "structured_other_branch":
            mapping["answer"] = {"parent": user_id, "message": refusal}
            if len(polls) > 1:
                append("image", final)
        elif outcome == "structured_output":
            append("answer", refusal)
            append("image", final)
        elif outcome == "structured_in_progress":
            append("answer", refusal)
            if len(polls) > 1:
                append("image", final)
        elif structured_policy or outcome in {"refused", "busy_and_refused", "direct_refusal"}:
            append("answer", refusal)
        elif outcome.startswith("policy_zh") and (len(polls) == 1 or outcome == "policy_zh_commentary"):
            if outcome == "policy_zh_other_branch":
                mapping["answer"] = {"parent": user_id, "message": refusal}
            else:
                append("answer", refusal)
        elif outcome == "late_tool_error":
            if len(polls) > 2:
                append("failed", {"author": {"role": "tool", "name": "image_gen"}, "status": "cancelled"})
        elif not confirmed_error and outcome not in {"timeout", "busy_timeout", "task_error_timeout"} and len(polls) > (
                2 if outcome == "terminal_active_task" else 1):
            append("image", final)
        if outcome == "wrong_branch_tool":
            mapping["sibling"] = {"parent": user_id, "message": {
                "author": {"role": "tool", "name": "image_gen"}, "status": "failed"}}
        return {"id": conversation_id, "mapping": mapping, "current_node": parent}

    backend._get_conversation = poll
    backend._query_backend_tasks = lambda **_: []
    if outcome == "terminal_active_task":
        backend._query_backend_tasks = lambda **_: [{"conversation_id": "one-conversation", "status": "running"}]
    if outcome == "task_error_timeout":
        backend._query_backend_tasks = lambda **_: [{"conversation_id": "one-conversation", "image_gen_message": {
            "metadata": {"is_error": True}, "content": {"content_type": "text", "parts": ["private task error"]}}}]
    backend._get_attachment_download_url = lambda *_: "https://example.test/fixture.png"
    backend.download_image_bytes = lambda _: [base64.b64decode(encoded)]
    backend._upload_image = lambda *_: dict(file_id="file-ref", mime_type="image/png",
                                            file_name="ref.png", width=4, height=4, file_size=100)
    payload = (ImageRequest(prompt=prompt) if outcome in {"generation", "policy_zh", "policy_zh_fallback"} else
               ImageEditRequest(prompt=prompt, reference_images=("data:image/png;base64," + encoded,)))
    if confirmed_error:
        with pytest.raises(ImageResultError) as failure:
            adapter.generate_images(payload, work)
        assert failure.value.reason == "image_upstream_turn_error"
        assert len(polls) == (3 if outcome == "terminal_changed" else 2)
        assert now[0] == poll_times[-1]
        assert now[0] - poll_times[0] == pytest.approx(10 * (len(polls) - 1))
        evidence = work.poll_evidence
        assert evidence["turn_check"] == "confirmed" and evidence["accepted"] == 0
        assert evidence["turn_code"] == "other" and evidence["turn_type"] == "server_error"
        assert evidence["notice_hint"] == "policy" and "policy_match" not in evidence
        assert "private-" not in json.dumps(evidence)
        usage.finish(work, "no_image", exit_code=0)
        event, = managed.query("model-test", 1)["row"]["recent_usage"]
        assert event["charge"] == "unknown" and event["diagnostic"]["code"] == failure.value.reason
        assert event["diagnostic"]["stage"] == "poll" and "image_poll_timeout" not in event
    elif structured_policy or confirmed_policy or outcome in {"refused", "tool_error", "late_tool_error", "sse_blocked",
                                                            "busy_and_refused", "mixed_text", "direct_refusal"}:
        typed_result = structured_policy or confirmed_policy or outcome in {"tool_error", "late_tool_error", "sse_blocked"}
        error = ImageResultError if typed_result else vendor.ImageContentPolicyError
        with pytest.raises(error) as failure:
            adapter.generate_images(payload, work)
        assert type(failure.value) is error
        expected_polls = {"sse_blocked": 0, "late_tool_error": 3}.get(outcome, 1)
        assert len(polls) == expected_polls
        usage.finish(work, "no_image" if typed_result else "worker_failed", exit_code=0 if typed_result else 1)
        event = managed.query("model-test", 1)["row"]["recent_usage"][-1]
        assert event["charge"] == "unknown"
        if outcome == "direct_refusal":
            assert work.poll_evidence["refusal_seen"] and "policy_match" not in work.poll_evidence
        if structured_policy:
            assert work.poll_evidence["policy_match"]
        if outcome == "sse_blocked":
            assert work.upstream_evidence["moderation_blocked"] is True
        if typed_result:
            policy = confirmed_policy or structured_policy or outcome == "sse_blocked"
            reason = "content_policy_violation" if policy else "image_result_missing"
            assert failure.value.reason == reason
            assert event["diagnostic"]["stage"] == ("stream" if outcome == "sse_blocked" else "poll")
            assert event["diagnostic"]["code"] == reason
        if confirmed_policy:
            assert now[0] == poll_times[0]
            assert "image_poll_timeout" not in event
            assert work.poll_evidence["policy_match"] is True
            if outcome == "policy_zh_commentary":
                assert work.poll_evidence["channel"] == "commentary"
        with pytest.raises(RuntimeError, match="unavailable"):
            managed.claim_generation(work.account_id, 30)
    elif outcome == "task_error_timeout":
        from cgimg.http_image_evidence import attribution

        with pytest.raises(vendor.ImageContentPolicyError):
            adapter.generate_images(payload, work)
        assert work.poll_evidence["timeout_with_task_error"] and work.poll_evidence["task_error_seen"]
        assert attribution({"code": "worker_failed", "poll": work.poll_evidence}) == "poll_timeout_with_task_error"
        assert "private task error" not in json.dumps(work.poll_evidence)
    elif outcome in {"timeout", "busy_timeout"}:
        with pytest.raises(vendor.ImagePollTimeoutError):
            adapter.generate_images(payload, work)
        assert now[0] == config.image_poll_timeout_secs
    else:
        assert adapter.generate_images(payload, work)[0]["b64_json"]
        assert len(polls) == {"terminal_active_task": 3, "structured_output": 1}.get(outcome, 2)
    assert all(value == "one-conversation" for value in polls)
    assert [urlsplit(url).path for _, url, _ in backend.session.calls] == [PREPARE, SUBMIT]


def _result_node(role, parent, *pointers, **fields):
    parts = [{"content_type": "image_asset_pointer", "asset_pointer": ptr} for ptr in pointers]
    return {"parent": parent, "message": {"author": {"role": role},
            "content": {"content_type": "multimodal_text", "parts": parts}, **fields}}


def test_recovery_selects_only_current_turn_original_image():
    nodes = {
        "old": _result_node("tool", None, "file-service://history"),
        "user": _result_node("user", "old", "sediment://input"),
        "sibling": _result_node("tool", "user", "sediment://sibling"),
        "call": _result_node("assistant", "user", "file-service://drawing-instruction",
                             recipient="image_gen.text2im"),
        "working": _result_node("tool", "call", "file-service://in-progress", status="in_progress"),
        "result": _result_node("tool", "working", "sediment://input", "file-service://uploaded",
                               "file-service://history", "sediment://sibling", "file-service://file_upload",
                               "file-service://output", "file-service://output",
                               "sediment://original", metadata={"asset_pointer": "sediment://preview"}),
        "more": _result_node("assistant", "result", "file-service://quoted"),
    }
    nodes["result"]["message"]["content"]["parts"].append("file-service://text")
    doc = {"id": "conversation", "current_node": "more", "mapping": nodes}
    ids = recovery_image_ids(SimpleNamespace(_cgimg_reference_ids={"uploaded"}), doc, "conversation", "user")
    assert ids == (["output"], ["original"])


@pytest.mark.parametrize("case", ["missing_id", "wrong_id", "wrong_document_id", "wrong_conversation_id",
                                  "no_current", "sibling_user", "bad_node_id", "bad_author", "cycle"])
def test_recovery_requires_chain_to_original_user(case):
    nodes = {"user": _result_node("user", None), "result": _result_node("tool", "user", "sediment://output")}
    doc = {"id": "conversation", "mapping": nodes, "current_node": "result"}
    if case == "wrong_document_id":
        doc["id"] = "elsewhere"
    elif case == "wrong_conversation_id":
        doc["conversation_id"] = "elsewhere"
    elif case == "no_current":
        del doc["current_node"]
    elif case == "sibling_user":
        nodes["other-user"] = _result_node("user", "user")
        nodes["result"]["parent"] = "other-user"
    elif case == "bad_node_id":
        nodes["result"]["message"]["id"] = "elsewhere"
    elif case == "bad_author":
        nodes["result"]["message"]["author"] = ""
    elif case == "cycle":
        nodes["result"]["parent"] = "result"
    message_id = {"wrong_id": "unrelated", "missing_id": None}.get(case, "user")
    assert recovery_image_ids(SimpleNamespace(), doc, "conversation", message_id) == ([], [])


@pytest.mark.parametrize("block", [
    "policy", "failure", "failed_tool", "mixed_policy", "unused_branch", "unnamed_tool_error",
])
def test_recovery_checks_terminal_evidence_before_picture(block):
    from services.openai_backend_api import ImageContentPolicyError

    refusal = {"metadata": {"moderation_response": {"blocked": True}}}
    if block == "failure":
        refusal = {"status": "failed", "author": {"role": "tool", "name": "image_gen"}}
    elif block == "failed_tool":
        refusal = {"metadata": {"is_error": True, "async_task_type": "image_gen"}}
    elif block == "unnamed_tool_error":
        refusal = {"status": "failed"}
    nodes = {"user": _result_node("user", None), "refusal": _result_node("tool", "user", **refusal),
             "image": _result_node("tool", "user" if block == "unused_branch" else "refusal", "sediment://out")}
    if block == "mixed_policy":
        nodes["refusal"]["message"].pop("metadata")
        nodes["image"]["message"]["content"]["parts"].append("Blocked by content policy.")
    doc = {"mapping": nodes, "current_node": "image"}
    if block in ("unused_branch", "unnamed_tool_error"):
        assert recovery_image_ids(SimpleNamespace(), doc, "one", "user") == ([], ["out"])
    else:
        expected = ImageContentPolicyError if block == "mixed_policy" else ImageResultError
        with pytest.raises(expected) as info:
            recovery_image_ids(SimpleNamespace(), doc, "one", "user")
        assert type(info.value) == expected
        if block == "policy":
            assert info.value.reason == "content_policy_violation"
