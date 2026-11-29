"""Exercise GIF recovery through the real vendor SSE and polling pipeline."""
import base64
import copy
import io
import json
from pathlib import Path

import pytest
from PIL import Image

from cgimg.http_web_gif import use_gif_results
from services.config import config
from services.openai_backend_api import OpenAIBackendAPI
from services.protocol import conversation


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
