"""Replay a completed image-tool stream through the managed submission and result path."""
import base64
from http.client import IncompleteRead
import json
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from cgimg import http_diagnostics as diag, http_generate as adapter, http_image_recovery
from cgimg import http_managed as managed, http_managed_usage as usage, http_upstream as upstream
from cgimg.http_api import ImageRequest
from cgimg.http_image_trace import ImageResultError
from services import openai_backend_api as vendor
from services.config import config
from tests.test_http_web_models import PREPARE, SUBMIT, Response, backend, generation_work, image_result


RESULT_PATH = "/backend-api/conversation/this-submission"


@pytest.mark.parametrize("after_poll", [False, True])
def test_gif_recovery_only_downloads_nested_original(tmp_path, monkeypatch, backend, after_poll):
    from tests.test_http_image_output import image_bytes
    from tests.test_http_web_gif import message

    work = generation_work(tmp_path, monkeypatch)
    work.deadline = time.monotonic() + 3
    monkeypatch.setitem(config.data, "image_poll_initial_wait_secs", 0)
    monkeypatch.setitem(config.data, "image_remove_conversation_after_result", False)
    monkeypatch.setattr(upstream, "_new_backend", lambda *_: backend)
    original = message(nested=True, scheme="sediment")
    original["content"]["parts"].insert(0, {"content_type": "image_asset_pointer",
                                            "asset_pointer": "file-service://preview", "mime_type": "image/png"})
    doc = {"id": "local", "current_node": "output", "mapping": {
        "user": {"message": {"author": {"role": "user"}}},
        "output": {"parent": "user", "message": original}}}
    raw = image_bytes("GIF", frames=2, duration=110)

    def stream(_backend, request):
        managed.mark_submit(work)
        work.submitted_message_id = "user"
        work.stream_conversation_id = "local"
        work.upstream_evidence = {"tool_invoked": True, "saw_done": True}
        if after_poll:
            raise vendor.ImagePollTimeoutError("timeout", "local")
        yield adapter.conversation.ImageOutput(kind="message", model=request.model, index=1, total=1,
                                                conversation_id="local", text="Working on it.")

    def resolve(identifier, files, sediments, *, poll):
        assert (identifier, files, sediments, poll) == ("local", [], ["gif-original"], False)
        return ["fixture"]

    monkeypatch.setattr(adapter.conversation, "stream_image_outputs", stream)
    backend._get_conversation = lambda identifier: doc if identifier == "local" else pytest.fail("unrelated read")
    backend.resolve_conversation_image_urls = resolve
    backend.download_image_bytes = lambda urls: [raw] if urls == ["fixture"] else pytest.fail("wrong image")
    payload = ImageRequest(prompt="Animate", model="gpt-image-2.6-flare", output_format="gif", frame_count=2)
    assert adapter.generate_images(payload, work) == [{"b64_json": base64.b64encode(raw).decode()}]
    assert work.poll_evidence["reads"] == work.poll_evidence["accepted"] == 1
    assert work.poll_evidence["candidates"] == 2
    assert work.poll_evidence["recovery"] == "recovered"
    usage.finish(work)


@pytest.mark.parametrize("case", [
    "late_image", "late_download", "never_ready", "already_polled", "polled_late_image", "polled_missing_file",
    "no_id", "nested_untrusted_id", "conflicting_ids",
    "plain_chat", "missing_done", "reset", "stream_block", "poll_block", "terminal_error", "revoked", "expired",
    "explicit_refusal", "error_envelope", "wrapped_error",
    "local_desktop", "local_project", "local_script", "local_tool_late", "local_tool_missing", "local_tool_no_id",
])
def test_completed_tool_result_is_recovered_on_the_same_submission(tmp_path, monkeypatch, caplog, backend, case):
    after_poll = case in {"already_polled", "polled_late_image", "polled_missing_file"}
    succeeds = case in {"late_image", "late_download", "polled_late_image", "local_tool_late"}
    local_without_tool = case in {"local_desktop", "local_project", "local_script"}
    missing_result = case in {"local_tool_missing", "local_tool_no_id"}
    expected_empty_reason = None
    if local_without_tool:
        expected_empty_reason = "local_file_required"
    elif missing_result:
        expected_empty_reason = "image_result_missing"
    work = generation_work(tmp_path, monkeypatch)
    now = [time.monotonic()]
    work.deadline = now[0] + (10 if after_poll else 3)

    def sleep(seconds):
        now[0] += seconds

    clock = SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0], sleep=sleep)
    monkeypatch.setattr(vendor, "time", clock)
    monkeypatch.setattr(upstream, "time", clock)
    monkeypatch.setattr(http_image_recovery, "time", clock)
    monkeypatch.setattr(diag, "time", clock)
    monkeypatch.setitem(config.data, "image_poll_initial_wait_secs", 0)
    monkeypatch.setitem(config.data, "image_poll_interval_secs", 1)
    monkeypatch.setitem(config.data, "image_poll_timeout_secs", 4)
    monkeypatch.setitem(config.data, "image_check_before_hit_enabled", False)
    monkeypatch.setitem(config.data, "image_settle_enabled", False)
    monkeypatch.setitem(config.data, "image_remove_conversation_after_result", False)
    del backend._report_progress
    monkeypatch.setattr(upstream, "_new_backend", lambda _, lease: upstream.install_hooks(backend, lease))
    monkeypatch.setattr(adapter.conversation, "_get_detailed_error_from_tasks", lambda *a, **kw: "")
    def tasks(**kwargs):
        assert after_poll, "Recovery must read only the submitted conversation"
        return []

    backend._query_backend_tasks = tasks
    backend.find_conversation_by_prompt = lambda *a, **kw: pytest.fail("searched conversation history")
    calls = []
    reads = []
    submitted_user = None
    encoded = image_result().data[0]["b64_json"]

    def stream():
        metadata = {"tool_invoked": case != "plain_chat" and not local_without_tool}
        if after_poll:
            metadata["turn_use_case"] = "image gen"
        event = {"type": "server_ste_metadata", "metadata": metadata}
        if case == "nested_untrusted_id":
            event["metadata"]["conversation_id"] = "this-submission"
        elif case not in {"no_id", "local_tool_no_id"}:
            event["v"] = {"conversation_id": "this-submission"}
        yield b"data: " + json.dumps(event).encode()
        if case == "conflicting_ids":
            yield b'data: {"conversation_id":"different-submission"}'
        if case == "stream_block":
            yield b'data: {"type":"moderation","moderation_response":{"blocked":true}}'
        if case == "revoked":
            yield b'data: {"type":"error","error":{"code":"token_revoked"}}'
        if case == "error_envelope":
            yield b'data: {"type":"error","error":{"code":"image_tool_failed"}}'
        if case == "wrapped_error":
            yield b'data: {"v":{"type":"error","error":{"code":"image_tool_failed"}}}'
        reply = {
            "explicit_refusal": "Blocked by content policy.",
            "late_image": "I'll generate the image so you can save it to your desktop.",
            "already_polled": "Please upload the project files.",
            "polled_late_image": "Please upload the project files.",
            "local_desktop": "另外，当前无法直接操作你电脑的桌面文件夹；我可以生成成品图片并提供文件。",
            "local_project": "请把项目文件发到这里，最好连同前几版的参数记录一起上传。",
            "local_script": "Please upload your script before I can render the changes.",
        }.get(case, "Working on it.")
        if case.startswith("local_tool_"):
            reply = "Please upload the project files."
        message = {"author": {"role": "assistant"}, "content": {"content_type": "text", "parts": [reply]}}
        yield b"data: " + json.dumps({"message": message}).encode()
        if case == "reset":
            raise IncompleteRead(b"fixture")
        if case == "expired":
            now[0] = work.deadline
        if case != "missing_done":
            yield b"data: [DONE]"

    def request(method, url, **options):
        nonlocal submitted_user
        path = urlsplit(url).path
        calls.append((method, path))
        response = Response()
        if path == PREPARE:
            return response
        if path == SUBMIT:
            submitted_user, = options["json"]["messages"]
            response.iter_lines = stream
            return response
        assert method == "GET" and path == RESULT_PATH
        reads.append(now[0])
        assert options["headers"]["Authorization"] == "Bearer synthetic-access"
        user_id = submitted_user["id"]
        mapping = {user_id: {"id": user_id, "parent": None, "message": submitted_user}}
        document = {"conversation_id": "this-submission", "current_node": user_id, "mapping": mapping}
        if case == "terminal_error":
            document["current_node"] = "reply"
            mapping["reply"] = {"parent": user_id, "message": {
                "author": {"role": "assistant"}, "metadata": {"is_error": True},
                "status": "finished_successfully", "channel": "final", "end_turn": True}}
        if case == "poll_block":
            document["current_node"] = "reply"
            mapping["reply"] = {"id": "reply", "parent": user_id, "message": {
                "id": "reply", "author": {"role": "assistant"}, "metadata": {"moderation_response": {"blocked": True}},
            }}
        if (case == "late_download" or (case in {"late_image", "local_tool_late"} and len(reads) == 2)
                or (case in {"polled_late_image", "polled_missing_file"} and len(reads) == 5)):
            document["current_node"] = "output"
            mapping["output"] = {"id": "output", "parent": user_id, "message": {
                "id": "output", "author": {"role": "tool", "name": "image_gen.text2im"},
                "status": "finished_successfully", "metadata": {"async_task_type": "image_gen"},
                "content": {"content_type": "multimodal_text", "parts": [
                    {"content_type": "image_asset_pointer", "asset_pointer": "sediment://result-only"}]},
            }}
        response.json = lambda: document
        return response

    backend.session.request = request
    backend.session.get = lambda url, **kw: backend.session.request("GET", url, **kw)
    def attachment_url(conversation, attachment):
        if case == "polled_missing_file" or (case == "late_download" and len(reads) == 1):
            return ""
        return f"https://example.test/{conversation}/{attachment}"

    backend._get_attachment_download_url = attachment_url

    def download(urls):
        assert urls == ["https://example.test/this-submission/result-only"] and succeeds
        return [base64.b64decode(encoded)]

    backend.download_image_bytes = download
    errors = {"stream_block": ImageResultError, "poll_block": ImageResultError,
              "revoked": managed.UpstreamIssue, "reset": IncompleteRead, "already_polled": vendor.ImagePollTimeoutError,
              "polled_missing_file": ImageResultError, "terminal_error": ImageResultError}
    payload = ImageRequest(prompt="Draw a red square")
    parent = SimpleNamespace(purpose="generate", image_route="generation", image_format="png",
                             image_upscale="auto", image_outcome="success" if succeeds else "failure")
    with caplog.at_level("INFO", logger="uvicorn.error"), diag.channel(parent) as channel:
        monkeypatch.setenv(diag._FD_ENV, channel["env"][diag._FD_ENV])
        diag.attach(work)
        if case in errors:
            with pytest.raises(errors[case]):
                adapter.generate_images(payload, work)
        elif case == "never_ready":
            try:
                result = adapter.generate_images(payload, work)
            except vendor.ImagePollTimeoutError:
                pass
            else:
                assert result == []
            assert reads and now[0] <= work.deadline
        else:
            result = adapter.generate_images(payload, work)
            assert result == ([{"b64_json": encoded}] if succeeds else [])
        if expected_empty_reason:
            assert diag.result_error(parent).reason == expected_empty_reason
            work.diagnostic_child = False
            usage.finish(work, "no_image", exit_code=0)
        if case == "already_polled":
            assert diag.result_error(parent).reason == "result_poll_timeout"
            assert work.poll_evidence["matched_reads"] == work.poll_evidence["reads"] == 5
            assert work.poll_evidence["task_reads"] == 4
            assert work.poll_evidence["recovery"] == "no_output"
            assert work.poll_evidence["accepted"] == 0
        if case == "polled_missing_file":
            assert diag.result_error(parent).reason == "image_result_missing"
            assert work.poll_evidence["recovery"] == "no_url"
            assert work.poll_evidence["accepted"] == work.poll_evidence["candidates"] == 1
        if case == "poll_block":
            assert diag.result_error(parent).reason == "content_policy_violation"
            assert work.poll_evidence["policy_match"] is True
        if case == "stream_block":
            assert diag.result_error(parent).reason == "content_policy_violation"
            assert diag.current_stage(work) == "stream" and work.upstream_evidence["moderation_blocked"] is True
        if case == "terminal_error":
            assert diag.result_error(parent).reason == "image_upstream_turn_error"
            assert work.poll_evidence["turn_check"] == "confirmed"
            assert work.poll_evidence["notice_hint"] == "empty"
    assert [call for call in calls if call[0] == "POST"] == [("POST", PREPARE), ("POST", SUBMIT)]
    if after_poll:
        assert len(reads) == 5  # The vendor window and one final GET of the same submission.
    elif succeeds or case in {"poll_block", "terminal_error"}:
        assert len(reads) == (1 if case == "poll_block" else 2)
    elif case == "local_tool_missing":
        assert reads
        assert all(started < work.deadline for started in reads)
    elif case != "never_ready":
        assert not reads
    timing, = [json.loads(r.getMessage()) for r in caplog.records
               if r.name == "uvicorn.error" and '"event":"image_worker_timing"' in r.getMessage()]
    timings = timing["timing_ms"]
    if after_poll:
        assert 0 <= timings["result_recovery"] <= 3000
    elif succeeds or case == "terminal_error":
        assert timings["result_recovery"] == 1000
    elif case in {"never_ready", "local_tool_missing"}:
        assert 0 < timings["result_recovery"] <= 3000
    elif case != "poll_block":
        assert "result_recovery" not in timings
    if succeeds:
        usage.finish(work)
    elif not expected_empty_reason:
        usage.finish(work, "worker_failed", exit_code=1)
    row = managed.query("model-test", 1)["row"]
    event, = row["recent_usage"]
    assert event["charge"] == ("used" if succeeds else "unknown")
    if case == "polled_missing_file":
        assert event["diagnostic"]["stage"] == "download"
        assert "image_poll_timeout" not in event
    if expected_empty_reason:
        assert event["code"] == "no_image"
        assert event["diagnostic"]["code"] == (
            "image_local_file_required" if local_without_tool else "image_result_missing"
        )
    if local_without_tool:
        assert event["diagnostic"]["stage"] == "stream"
    if succeeds:
        assert row["quota_remaining"] == 1
