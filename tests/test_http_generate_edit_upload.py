"""Check real vendor upload and reference payloads with an offline session."""
import base64
import io
import pytest
from PIL import Image

from cgimg import http_web_edit
from cgimg.engine.upstream_model import use_upstream_model
from cgimg.http_upstream_transport import _endpoint
from cgimg.http_web_edit import use_edit_uploads
from services.config import config
from services.openai_backend_api import ChatRequirements, OpenAIBackendAPI
from utils.helper import UpstreamHTTPError


class Response:
    text = ""

    def __init__(self, payload=None, *, status=200, headers=None):
        self.payload = payload or {}
        self.status_code = status
        self.headers = headers or {}

    def json(self):
        return self.payload


class Session:
    def __init__(self, url="https://blob.example.test/signed"):
        self.url = url
        self.headers = {"Authorization": "Bearer fixture-token"}
        self.calls = []
        self.put_responses = iter(())

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return Response({"upload_url": self.url, "file_id": "file-reference"})

    def put(self, url, **kwargs):
        self.calls.append(("PUT", url, kwargs))
        return next(self.put_responses, Response())


def backend(url="https://blob.example.test/signed"):
    client = OpenAIBackendAPI.__new__(OpenAIBackendAPI)
    client.session = Session(url)
    client.base_url = "https://chatgpt.com"
    client.user_agent = "fixture"
    client._headers = lambda _path, extra: extra
    return client


def image():
    data = io.BytesIO()
    Image.new("RGB", (64, 80), "blue").save(data, format="JPEG")
    return "data:image/jpeg;base64," + base64.b64encode(data.getvalue()).decode("ascii"), data.getvalue()


def test_upload_reuses_web_routes_and_never_forwards_bearer_to_signed_put():
    client = backend()
    encoded, raw = image()
    with use_edit_uploads(), use_upstream_model("gpt-image-2.5-flare"):
        uploaded = client._upload_image(encoded, "image_1.png")
        client._prepare_image_conversation("Edit", ChatRequirements("fixture"), "gpt-image-2")
        client._start_image_generation("Edit", ChatRequirements("fixture"), "", "gpt-image-2", [uploaded])
    create, put, complete, prepare, start = client.session.calls
    assert create[1] == "https://chatgpt.com/backend-api/files"
    assert create[2]["json"] == {"file_name": "image_1.jpg", "file_size": len(raw),
                                 "use_case": "multimodal", "width": 64, "height": 80}
    assert put[2]["headers"]["Authorization"] == ""
    assert put[2]["allow_redirects"] is False
    assert put[2]["data"] == raw
    assert complete[1].endswith("/files/file-reference/uploaded")
    assert prepare[2]["json"]["model"] == start[2]["json"]["model"] == "gpt-image-2.5-flare"
    message = start[2]["json"]["messages"][0]
    part = message["content"]["parts"][0]
    assert part["asset_pointer"] == "file-service://file-reference"
    assert part["mime_type"] == "image/jpeg"
    assert message["metadata"]["attachments"][0]["mime_type"] == "image/jpeg"
    assert "mimeType" not in message["metadata"]["attachments"][0]


def test_uploaded_reference_ids_are_removed_from_both_result_namespaces():
    client = backend()
    client._get_file_download_url = lambda identifier: "file:" + identifier
    client._get_attachment_download_url = lambda _conversation, identifier: "sediment:" + identifier
    with use_edit_uploads():
        client._upload_image(image()[0])
        assert client._resolve_image_urls("conversation", ["file-reference", "output"],
                                         ["file-reference", "final"]) == ["file:output", "sediment:final"]


def test_signed_upload_retries_only_the_same_put_before_submitting_once():
    client = backend()
    client.session.put_responses = iter([Response(status=500), Response(status=201)])
    encoded, raw = image()
    with use_edit_uploads():
        uploaded = client._upload_image(encoded)
        client._start_image_generation("Edit", ChatRequirements("fixture"), "", "gpt-image-2", [uploaded])
    create, failed, retried, complete, submit = client.session.calls
    assert [call[0] for call in (create, failed, retried, complete, submit)] == ["POST", "PUT", "PUT", "POST", "POST"]
    assert failed[1] == retried[1] == client.session.url
    assert failed[2]["data"] == retried[2]["data"] == raw
    assert failed[2]["headers"] == retried[2]["headers"]
    assert retried[2]["headers"]["Authorization"] == ""
    assert retried[2]["allow_redirects"] is False
    assert complete[1].endswith("/files/file-reference/uploaded")
    assert submit[1].endswith("/backend-api/f/conversation")


@pytest.mark.parametrize(("statuses", "headers"), [
    ((500, 503), {}),
    ((500,), {"Retry-After": "30"}),
    ((307,), {"Location": "https://redirect.example.test/file"}),
    ((403,), {}),
])
def test_signed_upload_rejection_never_confirms_or_submits(statuses, headers):
    client = backend()
    client.session.put_responses = iter([Response(status=status, headers=headers) for status in statuses])
    with use_edit_uploads(), pytest.raises(UpstreamHTTPError) as exc:
        client._upload_image(image()[0])
    assert exc.value.status_code == statuses[-1]
    assert [call[0] for call in client.session.calls] == ["POST", *(["PUT"] * len(statuses))]


@pytest.mark.parametrize(("last_clock", "timeouts"), [(103, [11, 8]), (111, [11])])
def test_signed_upload_retries_only_within_the_worker_deadline(monkeypatch, last_clock, timeouts):
    client = backend()
    client.session.put_responses = iter([Response(status=500), Response(status=500)])
    clock = iter((100, last_clock))
    monkeypatch.setattr(http_web_edit, "monotonic", lambda: next(clock))
    with use_edit_uploads(deadline=111), pytest.raises(UpstreamHTTPError, match="status=500"):
        client._upload_image(image()[0])
    assert [call[2]["timeout"] for call in client.session.calls if call[0] == "PUT"] == timeouts


def test_input_only_sse_ids_cannot_skip_polling(monkeypatch):
    client = backend()
    polls = []

    def poll(conversation_id, _timeout, files, sediments):
        polls.append((conversation_id, files.copy(), sediments.copy()))
        return ["output"], []

    client._poll_image_results = poll
    client._get_file_download_url = lambda identifier: "file:" + identifier
    monkeypatch.setitem(config.data, "image_check_before_hit_enabled", False)
    monkeypatch.setitem(config.data, "image_settle_enabled", False)
    with use_edit_uploads():
        client._upload_image(image()[0])
        urls = client.resolve_conversation_image_urls("conversation", ["file-reference"], ["file-reference"])
    assert polls == [("conversation", [], [])]
    assert urls == ["file:output"]


def test_poll_records_cannot_treat_echoed_input_as_generated_output():
    client = backend()

    def record(pointer):
        return {"message": {"author": {"role": "tool"}, "content": {
            "content_type": "multimodal_text", "parts": [{
                "content_type": "image_asset_pointer", "asset_pointer": pointer}]}}}

    data = {"mapping": {"input": record("file-service://file-reference"),
                        "output": record("sediment://output")}}
    with use_edit_uploads():
        client._upload_image(image()[0])
        records = client._extract_image_tool_records(data)
    assert len(records) == 1
    assert records[0]["message_id"] == "output"
    assert records[0]["file_ids"] == []
    assert records[0]["sediment_ids"] == ["output"]


def test_direct_retry_poll_also_discards_input_seeds(monkeypatch):
    client = backend()
    seen = []

    def poll(_backend, _conversation, _timeout, files, sediments):
        seen.append((files, sediments))
        return files, sediments

    monkeypatch.setattr(OpenAIBackendAPI, "_poll_image_results", poll)
    with use_edit_uploads():
        client._upload_image(image()[0])
        client._poll_image_results("conversation", initial_file_ids=["file-reference"],
                                   initial_sediment_ids=["output", "file-reference"])
    assert seen == [([], ["output"])]


@pytest.mark.parametrize("url", ["http://blob.example.test/upload", "https://user:password@blob.example.test/upload"])
def test_unsafe_upload_urls_fail_before_transfer_and_restore_hooks(url):
    client = backend(url)
    original = OpenAIBackendAPI._upload_image
    put = client.session.put
    with pytest.raises(ValueError, match="upload URL"):
        with use_edit_uploads():
            client._upload_image(image()[0])
    assert all(call[0] != "PUT" for call in client.session.calls)
    assert client.session.put == put
    assert OpenAIBackendAPI._upload_image is original


@pytest.mark.parametrize("value", ["/tmp/private.png", "https://example.test/image.png", "plain-base64"])
def test_upload_cannot_read_local_paths_or_fetch_user_urls(value):
    client = backend()
    with pytest.raises(ValueError, match="data URIs"):
        with use_edit_uploads():
            client._upload_image(value)
    assert client.session.calls == []


@pytest.mark.parametrize("path", ["/backend-api/files", "/backend-api/files/file-reference/uploaded"])
def test_authenticated_upload_failures_use_web_generation_evidence(path):
    assert _endpoint("https://chatgpt.com" + path) == ("generate", "web_generation")
