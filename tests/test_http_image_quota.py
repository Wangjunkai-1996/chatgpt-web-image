"""Replay the final upstream quota notice through the managed image worker."""
import base64
from io import StringIO
import json
import sys
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from cgimg import http_diagnostics as diag, http_generate as adapter, http_image_recovery
from cgimg import http_managed as managed, http_managed_usage as usage, http_upstream as upstream, http_worker
from cgimg.http_api import ImageEditRequest, ImageRequest
from cgimg.http_image_trace import ImageResultError
from services import openai_backend_api as vendor
from services.config import config
from tests.test_http_web_models import PREPARE, SUBMIT, Response, backend, generation_work, image_result


QUOTA_NOTICE = "你的套餐目前额度不足，暂时无法创建图像，不过 明天 19:32 后 会有更多额度可用。"
RESULT = "/backend-api/conversation/this-submission"


@pytest.mark.parametrize("output_format", ["png", "gif"])
def test_nested_reference_only_defers_gif_quota_notice(output_format):
    from cgimg.http_image_poll import poll_turn_error, recovery_image_ids

    reference = {"author": {"role": "assistant"}, "content": {"content_type": "multimodal_text", "parts": [
        {"content_type": "image_asset_pointer", "image_asset_pointer": {"asset_pointer": "sediment://private-file"}}]}}
    notice = {"author": {"role": "assistant"}, "recipient": "all", "channel": "final",
              "status": "finished_successfully", "content": {"content_type": "text", "parts": [QUOTA_NOTICE]}}
    doc = {"current_node": "reply", "mapping": {"user": {"message": {"author": {"role": "user"}}},
                                                "image": {"parent": "user", "message": reference},
                                                "reply": {"parent": "image", "message": notice}}}
    if output_format == "gif":
        assert poll_turn_error(doc, "c", "user", output_format=output_format) == ""
        assert recovery_image_ids(None, doc, "c", "user", output_format=output_format) == ([], [])
    else:
        with pytest.raises(ImageResultError) as error:
            poll_turn_error(doc, "c", "user", output_format=output_format)
        assert error.value.reason == "upstream_quota_exhausted"
        with pytest.raises(ImageResultError) as error:
            recovery_image_ids(None, doc, "c", "user", output_format=output_format)
        assert error.value.reason == "upstream_quota_exhausted"


@pytest.mark.parametrize("case", [
    "denied_edit", "denied_generation", "pending", "quoted", "echo", "unrelated", "unfinished", "hidden",
])
def test_quota_notice_requires_terminal_current_turn(tmp_path, monkeypatch, caplog, capsys, backend, case):
    work = generation_work(tmp_path, monkeypatch)
    now = [time.monotonic()]
    work.deadline = now[0] + 8

    def sleep(seconds):
        now[0] += seconds

    clock = SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0], sleep=sleep)
    monkeypatch.setattr(vendor, "time", clock)
    monkeypatch.setattr(upstream, "time", clock)
    monkeypatch.setattr(http_image_recovery, "time", clock)
    monkeypatch.setitem(config.data, "image_poll_initial_wait_secs", 0)
    monkeypatch.setitem(config.data, "image_poll_interval_secs", 1)
    monkeypatch.setitem(config.data, "image_check_before_hit_enabled", False)
    monkeypatch.setitem(config.data, "image_settle_enabled", False)
    monkeypatch.setitem(config.data, "image_remove_conversation_after_result", False)
    monkeypatch.setattr(upstream, "_new_backend", lambda _, lease: upstream.install_hooks(backend, lease))
    monkeypatch.setattr(adapter.conversation, "_get_detailed_error_from_tasks", lambda *a, **kw: "")
    backend._query_backend_tasks = lambda **_: []
    backend._upload_image = lambda *_: dict(file_id="file-input", mime_type="image/png",
                                           file_name="input.png", width=4, height=4, file_size=100)
    backend._get_attachment_download_url = lambda *_: "https://example.test/fixture.png"
    backend.find_conversation_by_prompt = lambda *a, **kw: pytest.fail("searched conversation history")
    encoded = image_result().data[0]["b64_json"]
    backend.download_image_bytes = lambda _: [base64.b64decode(encoded)]
    reply = f'海报文案为「{QUOTA_NOTICE}」' if case == "quoted" else QUOTA_NOTICE
    assistant = {"author": {"role": "assistant"}, "recipient": "all", "channel": "final",
                 "status": "finished_successfully", "content": {"content_type": "text", "parts": [reply]}}
    if case == "unfinished":
        assistant["status"] = "in_progress"
    elif case == "hidden":
        assistant["channel"] = "analysis"
    calls = []
    polls = 0
    user = None

    def stream():
        yield b'data: {"type":"server_ste_metadata","conversation_id":"this-submission","metadata":{"tool_invoked":false}}'
        yield b"data: " + json.dumps({"message": assistant}).encode()
        yield b"data: [DONE]"

    def request(method, url, **options):
        nonlocal user, polls
        path = urlsplit(url).path
        calls.append((method, path))
        response = Response()
        if path == PREPARE:
            return response
        if path == SUBMIT:
            user, = options["json"]["messages"]
            response.iter_lines = stream
            return response
        assert method == "GET" and path == RESULT
        assert options["headers"]["Authorization"] == "Bearer synthetic-access"
        polls += 1
        user_node = {**user, "id": "different-turn"} if case == "unrelated" and polls == 1 else user
        user_id = user_node["id"]
        mapping = {user_id: {"id": user_id, "parent": None, "message": user_node}}
        parent = user_id
        if case == "pending" and polls == 1:
            parent = "pending"
            mapping[parent] = {"parent": user_id, "message": {"id": parent, "status": "in_progress",
                               "author": {"role": "tool", "name": "image_gen.text2im"},
                               "metadata": {"async_task_type": "image_gen"}}}
        outcome = "reply"
        mapping[outcome] = {"parent": parent, "message": {**assistant, "id": outcome}}
        if polls > 1:
            outcome = "image"
            mapping[outcome] = {"parent": user_id, "message": {"id": outcome,
                "status": "finished_successfully", "author": {"role": "tool", "name": "image_gen.text2im"},
                "content": {"content_type": "multimodal_text", "parts": [
                    {"content_type": "image_asset_pointer", "asset_pointer": "sediment://output"}]}}}
        response.json = lambda: {"conversation_id": "this-submission", "current_node": outcome, "mapping": mapping}
        return response

    backend.session.request = request
    backend.session.get = lambda url, **options: backend.session.request("GET", url, **options)
    prompt = f"请将这段话印到海报上：{QUOTA_NOTICE.replace(' ', '  ')}" if case == "echo" else "Draw a red square"
    payload = (ImageRequest(prompt=prompt) if case == "denied_generation" else ImageEditRequest(
        prompt=prompt, reference_images=("data:image/png;base64," + encoded,)))
    denied = case.startswith("denied_")
    if case == "denied_edit":
        monkeypatch.setattr(sys, "stdin", StringIO(payload.model_dump_json()))
        http_worker._generate(work)
        assert json.loads(capsys.readouterr().out) == {"data": []}
    elif denied:
        with pytest.raises(ImageResultError) as failure:
            adapter.generate_images(payload, work)
        assert failure.value.reason == "upstream_quota_exhausted"
    else:
        assert adapter.generate_images(payload, work) == [{"b64_json": encoded}]
    assert calls == [("POST", PREPARE), ("POST", SUBMIT), *[("GET", RESULT)] * (1 if denied else 2)]
    if denied:
        assert diag.result_error(work).reason == "upstream_quota_exhausted"
    usage.finish(work, "no_image" if denied else None, exit_code=0)
    event, = managed.query("model-test", 1)["row"]["recent_usage"]
    assert event["charge"] == ("unknown" if denied else "used")
    if denied:
        assert event["diagnostic"]["code"] == "image_upstream_quota_exhausted"
    assert QUOTA_NOTICE not in caplog.text and reply not in json.dumps(event, ensure_ascii=False)
