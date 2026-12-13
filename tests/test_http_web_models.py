"""Offline contracts for ChatGPT web model and aspect settings."""
import base64
from http.client import IncompleteRead
import io
import json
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


def image_result(image=None):
    buffer = io.BytesIO()
    if image is None:
        image = Image.new("RGB", (4, 4), "red")
    image.save(buffer, format="PNG")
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


@pytest.mark.parametrize("fault,stage,code,charge", [
    ("prepare_429", "prepare", "upstream_429", "unused"),
    ("submit_429", "generate", "upstream_429", "unknown"),
    ("broken_stream", "stream", "upstream_stream_error", "unknown"),
    ("download_timeout", "download", "upstream_timeout", "unknown"),
])
def test_real_progress_and_failure_receipt(tmp_path, monkeypatch, backend, caplog, fault, stage, code, charge):
    from cgimg import http_managed_usage as usage
    work = generation_work(tmp_path, monkeypatch)
    del backend._report_progress  # Exercise the real vendor callback and streaming iterator.
    backend.resolve_conversation_image_urls = lambda *_args, **_kwargs: ["https://files.example.test/result"]
    backend.session.get = lambda url, **kwargs: backend.session.request("GET", url, **kwargs)

    def incomplete():
        yield b'data: {"type":"progress"}'
        raise IncompleteRead(b"synthetic private bytes")

    def request(method, url, **_kwargs):
        response = Response()
        if method == "GET":
            assert fault == "download_timeout" and url == "https://files.example.test/result"
            raise TimeoutError("synthetic private detail")
        path = urlsplit(url).path
        if (fault == "prepare_429" and path == PREPARE) or (fault == "submit_429" and path == SUBMIT):
            response.status_code, response.text = 429, "{}"
        if fault == "broken_stream" and path == SUBMIT:
            response.iter_lines = incomplete
        return response

    backend.session.request = request
    monkeypatch.setattr(upstream, "_new_backend", lambda _, lease: upstream.install_hooks(backend, lease))
    with pytest.raises((managed.UpstreamIssue, IncompleteRead, TimeoutError)):
        adapter.generate_images(ImageRequest(prompt="private request fixture"), work)
    usage.finish(work, "worker_failed", exit_code=1)
    row = managed.query("model-test", 1)["row"]
    event = row["recent_usage"][-1]
    detail = event["diagnostic"]
    expected_balance = 2 if fault == "prepare_429" else None
    assert (event["outcome"], event["charge"], row["quota_remaining"]) == ("failure", charge, expected_balance)
    assert (detail["stage"], detail["code"]) == (stage, code)
    assert event.get("http_status") == (429 if fault.endswith("_429") else None)
    logs = [json.loads(record.getMessage()) for record in caplog.records if record.name == "cgimg.http_diagnostics"]
    assert len(logs) == 1 and all(logs[0][key] == detail[key] for key in ("id", "stage", "code"))
    assert logs[0]["exit_code"] == 1 and "private" not in json.dumps(logs)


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
    if outcome in {"early_close", "close_error"}:
        assert len(adapter.generate_images(payload)) == 1
    else:
        with pytest.raises(RuntimeError, match="synthetic"):
            adapter.generate_images(payload)
    assert closed == ["gpt-image-2.6-flare"]
    if previous is None:
        assert MODEL_KEY not in config.data
    else:
        assert config.data[MODEL_KEY] == previous


@pytest.mark.parametrize(("entry", "size", "aspect", "hint"), [
    ("cli", "3:4", "3:4", None),
    ("edit", "1600x2240", None, "5:7"),
    ("edit", "5:7", None, "5:7"),
    ("generate", "21:9", None, "7:3"),
    ("generate", "1536x1024", "3:2", None),
    ("edit", "1200x1800", "2:3", None),
    ("generate", "1601x1024", None, "1601:1024"),
])
def test_aspect_on_image_submit(monkeypatch, tmp_path, backend, entry, size, aspect, hint):
    source = None
    if size == "1536x1024":
        source = Image.new("RGB", (1536, 1024), "red")
        source.putpixel((0, 0), (0, 0, 255))
        source.putpixel((1535, 1023), (0, 255, 0))
    encoded = image_result(source).data[0]["b64_json"]
    backend.resolve_conversation_image_urls = lambda *args, **kwargs: ["synthetic-image"]
    backend.download_image_bytes = lambda _urls: [base64.b64decode(encoded)]
    monkeypatch.setattr(adapter.conversation, "save_image_bytes", lambda *_: "")

    def outputs(request):
        return adapter.conversation.stream_image_outputs(backend, request)

    original_post = backend.session.post
    if entry == "cli":
        monkeypatch.setattr(engine, "stream_image_outputs_with_pool", outputs)
        assert engine.generate_image("Draw", aspect=size, enhance=False, out_dir=str(tmp_path))
    else:
        monkeypatch.setattr(adapter, "stream_image_outputs_with_pool", outputs)
        if entry == "edit":
            backend._upload_image = lambda *_: dict(file_id="file-ref", mime_type="image/png",
                                                    file_name="ref.png", width=4, height=4, file_size=100)
            payload = ImageEditRequest(prompt="Draw", size=size, reference_images=("data:image/png;base64," + encoded,))
        else:
            payload = ImageRequest(prompt="Draw", size=size)
        result, = adapter.generate_images(payload)
        with Image.open(io.BytesIO(base64.b64decode(result["b64_json"]))) as image:
            assert image.size == payload.target_size
            if source is not None:
                assert image.tobytes() == source.tobytes()
            else:
                assert image.getextrema() == ((255, 255), (0, 0), (0, 0))
    assert backend.session.post == original_post
    assert [urlsplit(url).path for _, url, _ in backend.session.calls] == [PREPARE, SUBMIT]
    prepare, submit = [options["json"] for _, _, options in backend.session.calls]
    assert "image_generation_settings" not in prepare["partial_query"].get("metadata", {})
    message = submit["messages"][0]
    if aspect is None:
        assert "image_generation_settings" not in message["metadata"]
    else:
        assert message["metadata"]["image_generation_settings"] == {"aspect_ratio": aspect, "image_count": 1}
    assert message["metadata"]["system_hints"] == ["picture_v2"]
    prompt = "Draw" if hint is None else f"Draw\n\nUse a {hint} aspect ratio for the image canvas."
    expected_prompt = adapter.conversation.prompt_with_global_system(
        adapter.conversation.build_image_prompt(prompt, size=None))
    assert prepare["partial_query"]["content"]["parts"] == [expected_prompt]
    assert message["content"]["parts"][-1] == expected_prompt
    if entry == "edit":
        assert message["metadata"]["attachments"][0]["id"] == "file-ref"
        assert message["content"]["parts"][0]["mime_type"] == "image/png"
