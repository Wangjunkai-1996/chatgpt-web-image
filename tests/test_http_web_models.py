"""Offline contracts for ChatGPT web model and aspect settings."""
import base64
import io
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from PIL import Image

from cgimg import http_generate as adapter, http_managed as managed, http_upstream as upstream
from cgimg.engine import generate as engine
from cgimg.http_api import ImageEditRequest, ImageRequest
from cgimg.http_leases import LeaseBusy
from services.config import config
from services.openai_backend_api import ChatRequirements, OpenAIBackendAPI

MODEL_KEY = "default_upstream_model_name"
MODELS = [
    "gpt-image-2.5-flare", "gpt-image-2.5-sunburst",
    "gpt-image-2.5-flare-2026-09-08", "gpt-image-2.5-sunburst-2026-09-08",
    "gpt-image-2.6-flare", "gpt-image-2.6-sunburst",
]
PREPARE = "/backend-api/f/conversation/prepare"
SUBMIT = "/backend-api/f/conversation"


class Response:
    status_code = 200
    headers = {}

    def json(self):
        return {"conduit_token": "synthetic-conduit"}

    def iter_lines(self):
        yield b"data: [DONE]"

    def close(self):
        pass


class Session:
    def __init__(self):
        self.headers = {"Authorization": "Bearer synthetic-access"}
        self.calls = []

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return Response()


def image_result():
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(buffer, format="PNG")
    return SimpleNamespace(kind="result", conversation_id="", data=[{
        "b64_json": base64.b64encode(buffer.getvalue()).decode(),
    }])


@pytest.fixture
def backend(monkeypatch):
    api = OpenAIBackendAPI.__new__(OpenAIBackendAPI)
    api.base_url = "https://chatgpt.com"
    api.access_token = "synthetic-access"
    api.session = Session()
    api._headers = lambda _path, extra=None: api.session.headers | (extra or {})
    api._bootstrap = lambda: None
    api._report_progress = lambda _: None
    api._get_chat_requirements = lambda: ChatRequirements("synthetic-sentinel")
    api.close = lambda: None
    monkeypatch.setattr(adapter.image_thinking, "_level", None)
    return api


def generation_work(tmp_path, monkeypatch):
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path))
    managed.receive("model-test", 1, {
        "expected_target_instance": "image-test", "operation_id": str(uuid4()),
        "managed_revision": 1, "desired_state": "active", "reason": "enroll", "permanent": False,
        "credentials": {"access_token": "synthetic-access", "refresh_token": "synthetic-refresh",
                        "expected_email": "model@example.test"},
    }, b"d" * 32)
    work = managed.claim_maintenance()
    managed.complete_validation(work, upstream.Proof("user", "model@example.test", "personal", 2, None))
    return managed.claim_generation(work.account_id, 90)


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("is_managed", [False, True])
def test_exact_model_on_prepare_and_submit(monkeypatch, tmp_path, backend, model, is_managed):
    monkeypatch.setitem(config.data, MODEL_KEY, "gpt-6")
    work = generation_work(tmp_path, monkeypatch) if is_managed else None
    states = []

    def outputs(api, request):
        assert request.model == "gpt-image-2"  # Preserve the vendor picture route.
        assert list(api.stream_conversation(prompt=request.prompt, model=request.model,
                                            system_hints=["picture_v2"])) == ["[DONE]"]
        if work:
            states.append(managed.may_have_submitted(work))
        yield image_result()

    if work:
        monkeypatch.setattr(upstream, "refresh_if_due", lambda _: "synthetic-access")
        monkeypatch.setattr(upstream, "_new_backend", lambda _token, lease: upstream.install_hooks(backend, lease))
        monkeypatch.setattr(adapter.conversation, "stream_image_outputs", outputs)
        assert not managed.may_have_submitted(work)
    else:
        monkeypatch.setattr(adapter, "stream_image_outputs_with_pool", lambda request: outputs(backend, request))

    assert len(adapter.generate_images(ImageRequest(prompt="Draw a red square", model=model), work)) == 1
    assert [(method, urlsplit(url).path) for method, url, _ in backend.session.calls] == [
        ("POST", PREPARE), ("POST", SUBMIT),
    ]
    for _, url, options in backend.session.calls:
        assert urlsplit(url).netloc == "chatgpt.com"
        assert options["json"]["model"] == model
        assert options["json"]["system_hints"] == ["picture_v2"]
    assert config.data[MODEL_KEY] == "gpt-6"
    if work:
        assert states == [True]
        with pytest.raises(LeaseBusy):
            backend.session.post("https://chatgpt.com" + SUBMIT)
        assert len(backend.session.calls) == 2


@pytest.mark.parametrize("previous", [None, "gpt-6"])
@pytest.mark.parametrize("outcome", ["error", "early_close", "close_error"])
def test_model_scope_restored_after_failure_or_generator_close(monkeypatch, previous, outcome):
    if previous is None:
        monkeypatch.delitem(config.data, MODEL_KEY, raising=False)
    else:
        monkeypatch.setitem(config.data, MODEL_KEY, previous)
    closed = []

    def outputs(_request):
        try:
            assert config.default_upstream_model_name == "gpt-image-2.6-flare"
            if outcome == "error":
                raise RuntimeError("synthetic generation failure")
            yield image_result()
            pytest.fail("generation must stop after the requested image count")
        finally:
            closed.append(config.default_upstream_model_name)
            if outcome == "close_error":
                raise RuntimeError("synthetic close failure")

    monkeypatch.setattr(adapter, "stream_image_outputs_with_pool", outputs)
    payload = ImageRequest(prompt="Draw", model="gpt-image-2.6-flare")
    if outcome == "early_close":
        assert len(adapter.generate_images(payload)) == 1
    else:
        with pytest.raises(RuntimeError, match="synthetic"):
            adapter.generate_images(payload)
    assert closed == ["gpt-image-2.6-flare"]
    if previous is None:
        assert MODEL_KEY not in config.data
    else:
        assert config.data[MODEL_KEY] == previous


@pytest.mark.parametrize(("size", "aspect"), [("3:4", "3:4"), ("320x130", "16:9")])
def test_aspect_on_image_submit(monkeypatch, tmp_path, backend, size, aspect):
    encoded = image_result().data[0]["b64_json"]
    backend.resolve_conversation_image_urls = lambda *args, **kwargs: ["synthetic-image"]
    backend.download_image_bytes = lambda _urls: [base64.b64decode(encoded)]
    monkeypatch.setattr(adapter.conversation, "save_image_bytes", lambda *_: "")

    def outputs(request):
        return adapter.conversation.stream_image_outputs(backend, request)

    original_post = backend.session.post
    if size == "3:4":
        monkeypatch.setattr(engine, "stream_image_outputs_with_pool", outputs)
        assert engine.generate_image("Draw", aspect=size, enhance=False, out_dir=str(tmp_path))
    else:
        monkeypatch.setattr(adapter, "stream_image_outputs_with_pool", outputs)
        backend._upload_image = lambda *_: dict(file_id="file-ref", mime_type="image/png",
                                                file_name="ref.png", width=4, height=4, file_size=100)
        payload = ImageEditRequest(prompt="Draw", size=size, reference_images=("data:image/png;base64," + encoded,))
        assert adapter.generate_images(payload)
    assert backend.session.post == original_post
    assert [urlsplit(url).path for _, url, _ in backend.session.calls] == [PREPARE, SUBMIT]
    prepare, submit = [options["json"] for _, _, options in backend.session.calls]
    assert "image_generation_settings" not in prepare["partial_query"].get("metadata", {})
    message = submit["messages"][0]
    assert message["metadata"]["image_generation_settings"] == {"aspect_ratio": aspect, "image_count": 1}
    assert message["metadata"]["system_hints"] == ["picture_v2"]
    expected_prompt = adapter.conversation.prompt_with_global_system(
        adapter.conversation.build_image_prompt("Draw", size=None))
    assert prepare["partial_query"]["content"]["parts"] == [expected_prompt]
    assert message["content"]["parts"][-1] == expected_prompt
    if size == "320x130":
        assert message["metadata"]["attachments"][0]["id"] == "file-ref"
        assert message["content"]["parts"][0]["mime_type"] == "image/png"
