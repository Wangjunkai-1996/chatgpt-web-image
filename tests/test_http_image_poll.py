"""The managed HTTP poller keeps image input, output and refusal evidence distinct."""
import base64
import json
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from cgimg import http_generate as adapter, http_managed as managed, http_managed_usage as usage, http_upstream as upstream
from cgimg.http_api import ImageEditRequest, ImageRequest
from services.config import config
from tests.test_http_web_models import PREPARE, SUBMIT, Response, backend, generation_work, image_result


@pytest.mark.parametrize("outcome", ["generation", "edit", "refused", "tool_error", "sse_blocked", "timeout"])
def test_managed_poll_distinguishes_tool_input_from_refusal(monkeypatch, tmp_path, backend, outcome):
    from services import openai_backend_api as vendor

    prompt = "Draw an insurance policy booklet"
    work = generation_work(tmp_path, monkeypatch)
    encoded = image_result().data[0]["b64_json"]
    monkeypatch.setattr(upstream, "_new_backend", lambda _, lease: upstream.install_hooks(backend, lease))
    events = [
        b'data: {"conversation_id":"one-conversation","type":"server_ste_metadata","metadata":{"turn_use_case":"image gen"}}',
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

    monkeypatch.setattr(vendor, "time", SimpleNamespace(
        time=lambda: now[0], monotonic=lambda: now[0], sleep=advance))
    args = {"author": {"role": "assistant"}, "recipient": "image_gen.text2im",
            "content": {"content_type": "code", "text": json.dumps({"prompt": prompt, "n": 1})}}
    if outcome == "tool_error":
        args["metadata"] = {"is_error": True}
    refusal = {"author": {"role": "assistant"}, "content": {"parts": ["Blocked by content policy."]}}
    final = {"author": {"role": "tool"}, "content": {"parts": [
        {"asset_pointer": "sediment://completed-image"}]}}
    polls = []

    def poll(conversation_id):
        polls.append(conversation_id)
        mapping = {"args": {"message": args}}
        if outcome == "refused":
            mapping["answer"] = {"message": refusal}
        elif outcome != "timeout" and len(polls) > 1:
            mapping["image"] = {"message": final}
        return {"mapping": mapping}

    backend._get_conversation = poll
    backend._query_backend_tasks = lambda **_: []
    backend._get_attachment_download_url = lambda *_: "https://example.test/fixture.png"
    backend.download_image_bytes = lambda _: [base64.b64decode(encoded)]
    backend._upload_image = lambda *_: dict(file_id="file-ref", mime_type="image/png",
                                            file_name="ref.png", width=4, height=4, file_size=100)
    payload = (ImageEditRequest(prompt=prompt, reference_images=("data:image/png;base64," + encoded,))
               if outcome == "edit" else ImageRequest(prompt=prompt))
    if outcome in {"refused", "tool_error", "sse_blocked"}:
        with pytest.raises(vendor.ImageContentPolicyError):
            adapter.generate_images(payload, work)
        assert polls == ([] if outcome == "sse_blocked" else ["one-conversation"])
        usage.finish(work, "worker_failed", exit_code=1)
        assert managed.query("model-test", 1)["row"]["recent_usage"][-1]["charge"] == "unknown"
        with pytest.raises(RuntimeError, match="unavailable"):
            managed.claim_generation(work.account_id, 30)
    elif outcome == "timeout":
        with pytest.raises(vendor.ImagePollTimeoutError):
            adapter.generate_images(payload, work)
        assert now[0] == config.image_poll_timeout_secs
    else:
        assert adapter.generate_images(payload, work)[0]["b64_json"]
        assert len(polls) == 2
    assert all(value == "one-conversation" for value in polls)
    assert [urlsplit(url).path for _, url, _ in backend.session.calls] == [PREPARE, SUBMIT]
