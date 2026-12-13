"""Exercise GIF recovery through the real vendor SSE and polling pipeline."""
import base64
import copy
import io
import json
from pathlib import Path

import pytest
from PIL import Image

from cgimg.http_image_poll import recovery_image_ids
from cgimg.http_image_trace import ImageResultError
from cgimg.http_web_gif import use_gif_results
from services.config import config
from services.openai_backend_api import OpenAIBackendAPI
from services.protocol import conversation
from tests.test_http_web_gif import message


def _document(item):
    return {"id": "local", "current_node": "output", "mapping": {
        "user": {"id": "user", "message": {"id": "user", "author": {"role": "user"}}},
        "output": {"id": "output", "parent": "user", "message": {"id": "output", "recipient": "all", **item}}}}


@pytest.mark.parametrize("shape", ["flat", "nested", "both"])
@pytest.mark.parametrize("scheme,expected", [("file-service", (["gif-original"], [])),
                                            ("sediment", ([], ["gif-original"]))])
def test_gif_original_matches_across_stream_records_and_recovery(shape, scheme, expected):
    item = message(nested=shape != "flat", scheme=scheme)
    if shape == "both":
        part = item["content"]["parts"][0]
        part["asset_pointer"] = f"{scheme}://gif-original"
        part["image_asset_pointer"]["asset_pointer"] = "file-service://different-inner"
    item["content"]["parts"] *= 2
    doc = _document(item)
    before = copy.deepcopy(doc)
    event = {"message": doc["mapping"]["output"]["message"]}
    state = conversation.ConversationState()
    backend = OpenAIBackendAPI.__new__(OpenAIBackendAPI)
    with use_gif_results():
        conversation.update_conversation_state(state, json.dumps(event), event)
        record, = backend._extract_image_tool_records(doc)
    assert (state.file_ids, state.sediment_ids) == expected
    assert (record["file_ids"], record["sediment_ids"]) == expected
    assert recovery_image_ids(backend, doc, "local", "user", output_format="gif") == expected
    if shape == "nested":
        assert recovery_image_ids(backend, doc, "local", "user", output_format="png") == ([], [])
    assert doc == before


def test_gif_recovery_excludes_other_turns_uploads_and_unfinished_assets():
    backend = OpenAIBackendAPI.__new__(OpenAIBackendAPI)
    backend._cgimg_reference_ids = {"upload"}
    doc = _document(message(role="assistant", nested=True))
    mapping = doc["mapping"]
    for key in ("user", "sibling", "history"):
        node = mapping.setdefault(key, {"parent": "user" if key == "sibling" else None,
                                       "message": {"author": {"role": "tool"}}})
        node["message"]["content"] = {"content_type": "multimodal_text", "parts": [
            {"content_type": "image_asset_pointer", "image_asset_pointer": {"asset_pointer": f"sediment://{key}"}}]}
    mapping["user"]["parent"] = "history"
    output = mapping["output"]["message"]
    parts = output["content"]["parts"]
    original = parts.pop()
    for identifier in ("user", "sibling", "history", "upload", "file_upload"):
        parts.append({"content_type": "image_asset_pointer", "asset_pointer": f"file-service://{identifier}",
                      "mime_type": "image/gif"})
    parts.extend(message(progress=48)["content"]["parts"])
    parts.append({"content_type": "image_asset_pointer", "asset_pointer": "file-service://preview",
                  "mime_type": "image/png"})

    def recover():
        return recovery_image_ids(backend, doc, "local", "user", output_format="gif")

    assert recover() == ([], [])
    parts.extend([original, {**original, "asset_pointer": "file-service://second"}, original])
    assert recover() == (["gif-original", "second"], [])
    assert recovery_image_ids(backend, doc, "local", "other", output_format="gif") == ([], [])
    for change in ({"status": "in_progress"}, {"recipient": "image_gen"}, {"metadata": {}}):
        mapping["output"]["message"] = {**output, **change}
        assert recover() == ([], [])
    mapping["output"]["message"] = {**output, "status": "failed"}
    with pytest.raises(ImageResultError, match="no image"):
        recover()


@pytest.mark.parametrize("patch_only", [False, True])
def test_incomplete_sse_with_text_polls_and_returns_original_animation(monkeypatch, patch_only):
    final = json.loads((Path(__file__).parent / "fixtures/web_gif_result.json").read_text())
    partial = copy.deepcopy(final)
    partial["status"] = "in_progress"
    partial["content"]["parts"][0]["metadata"]["generation"]["height"] = 100
    initial = {"conversation_id": "fixture-conversation", "message": partial}
    if patch_only:
        initial = {"conversation_id": "fixture-conversation", "o": "patch",
                   "v": [{"p": "/message/content/parts/0/asset_pointer",
                          "v": "sediment://untyped-preview"}]}
    events = [initial,
              {"message": {"author": {"role": "assistant"}, "content": {
                  "content_type": "text", "parts": ["Working on your animation"]}}}]
    backend = OpenAIBackendAPI.__new__(OpenAIBackendAPI)
    backend.stream_conversation = lambda **_: iter([*(json.dumps(item) for item in events), "[DONE]"])
    backend._query_backend_tasks = lambda **_: []
    backend._get_conversation = lambda _: {"mapping": {"final": {"message": final}}}
    resolved = []

    def resolve(conversation_id, attachment_id):
        resolved.append((conversation_id, attachment_id))
        return "https://fixture.invalid/original.gif"

    buffer = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(buffer, format="GIF", save_all=True,
        append_images=[Image.new("RGB", (4, 4), "blue")], duration=[110, 110], loop=0)
    raw = buffer.getvalue()
    backend._get_attachment_download_url = resolve
    backend.download_image_bytes = lambda _: [raw]
    monkeypatch.setattr(conversation, "save_image_bytes", lambda *_: "")
    monkeypatch.setattr(conversation, "_get_detailed_error_from_tasks", lambda *_a, **_k: "")
    monkeypatch.setitem(config.data, "image_poll_initial_wait_secs", 0)
    monkeypatch.setitem(config.data, "image_check_before_hit_enabled", False)
    monkeypatch.setitem(config.data, "image_settle_enabled", False)
    with use_gif_results():
        outputs = list(conversation.stream_image_outputs(backend, conversation.ConversationRequest(
            model="gpt-image-2", prompt="fixture animation")))
    results = [output for output in outputs if output.kind == "result"]
    assert len(results) == 1
    assert base64.b64decode(results[0].data[0]["b64_json"]) == raw
    assert resolved == [("fixture-conversation", "file_00000000000000000000000000000000")]
