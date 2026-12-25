"""Multipart edit contracts with a local dispatch stub; no account/network use."""
import base64
import io
import json

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import ValidationError

from cgimg import http_edits
from cgimg.http_api import ImageEditRequest, create_app
from cgimg.http_capacity import NoAccountsConfigured, RequestDeadlineExceeded
from cgimg.http_dispatch import CapacityError
from cgimg.http_error_report import report

KEY = "edit-api-key-long-enough-for-local-tests"
HEADERS = {"Authorization": f"Bearer {KEY}"}


def picture(fmt="PNG", *, animated=False, color="red"):
    image = Image.new("RGB", (4, 4), color)
    output = io.BytesIO()
    options = {"save_all": True, "append_images": [Image.new("RGB", (4, 4), "blue")]} if animated else {}
    image.save(output, format=fmt, **options)
    return output.getvalue()


@pytest.fixture
def api():
    app = create_app(KEY)
    seen = []
    app.state.accounts = lambda: [{"access_token": "local-test-account"}]
    app.state.generate = lambda payload: seen.append(payload) or [{"b64_json": "result"}] * payload.n
    with TestClient(app) as client:
        yield app, client, seen


def post(client, *, images=None, fields=None, extra=(), headers=HEADERS):
    values = {"model": "gpt-image-2.5-sunburst", "prompt": "Edit these references", **(fields or {})}
    parts = [(key, (None, str(value))) for key, value in values.items()]
    parts += images if images is not None else [("image", ("reference.png", picture(), "image/png"))]
    return client.post("/v2/images/edits", headers=headers, files=[*parts, *extra])


@pytest.mark.parametrize("field,count", [("image", 1), ("image", 8), ("image[]", 2)])
def test_uploads_reuse_generation_dispatch(api, field, count):
    _, client, seen = api
    raw = picture()
    images = [(field, (f"ref-{index}.png", raw, "image/png")) for index in range(count)]
    response = post(client, images=images, fields={"n": 2, "stream": "false", "size": "1536x1024", "quality": "high",
                                                  "upscale": "true"})
    assert response.status_code == 200
    assert len(response.json()["data"]) == 2
    payload = seen[0]
    assert isinstance(payload, ImageEditRequest)
    assert payload.upscale is True
    assert (payload.model, payload.n, payload.size, payload.quality) == ("gpt-image-2.5-sunburst", 2, "1536x1024", "high")
    assert len(payload.reference_images) == count
    assert all(base64.b64decode(value.partition(",")[2]) == raw for value in payload.reference_images)
    restored = ImageEditRequest.model_validate_json(payload.model_dump_json())
    assert restored.model_dump() == payload.model_dump()
    assert restored._deadline is None and payload._deadline is not None


def test_mixed_image_aliases_preserve_order(api):
    _, client, seen = api
    png, jpeg = picture(), picture("JPEG")
    response = post(client, images=[("image", ("a.png", png, "image/png")), ("image[]", ("b.jpg", jpeg, "image/jpeg"))])
    assert response.status_code == 200
    assert [base64.b64decode(value.partition(",")[2]) for value in seen[0].reference_images] == [png, jpeg]


def test_edit_accepts_size_preset(api):
    _, client, seen = api
    assert post(client, fields={"size": "5:7"}).status_code == 200
    assert seen[0].target_size == (1600, 2240)


def test_forwarded_default_options_are_accepted(api):
    _, client, seen = api
    assert post(client, fields={"background": "auto", "moderation": "auto", "input_fidelity": "auto"}).status_code == 200
    assert "input_fidelity" not in seen[0].model_dump()
    assert "background" not in seen[0].model_dump()
    assert "moderation" not in seen[0].model_dump()


@pytest.mark.parametrize("fields", [
    {"n": "1.0"}, {"n": "true"}, {"n": 0}, {"n": 5}, {"stream": "True"}, {"stream": "1"},
    {"partial_images": "true"}, {"partial_images": "1"}, {"partial_images": "0.0"},
    {"input_fidelity": "high"}, {"background": "transparent"}, {"moderation": "low"}, {"response_format": "url"},
    {"image": "https://invalid.test/private.png"}, {"image[]": "data:image/png;base64,aA=="},
    {"reference_images": "file:///tmp/private.png"}, {"prompt": " "},
    {"upscale": "yes"}, {"upscale": "true", "model": "gpt-image-2.6-flare", "output_format": "gif"},
])
def test_unsupported_fields_never_dispatch(api, fields):
    _, client, seen = api
    response = post(client, fields=fields)
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"
    if "input_fidelity" in fields:
        assert response.json()["error"]["param"] == "input_fidelity"
        assert "'auto'" in response.json()["error"]["message"]
    assert seen == []


@pytest.mark.parametrize("count", [0, 9])
def test_reference_count_is_bounded(api, count):
    _, client, seen = api
    response = post(client, images=[("image", ("a.png", picture(), "image/png"))] * count)
    assert response.status_code == 400
    assert seen == []


@pytest.mark.parametrize("extra", [
    [("n", (None, "1")), ("n", (None, "2"))],
    [("stream", (None, "false")), ("stream", (None, "true"))],
    [("mask", ("private-name.png", b"private-body", "image/png"))],
])
def test_duplicate_scalars_and_unsupported_files_are_rejected(api, extra):
    _, client, seen = api
    response = post(client, extra=extra)
    assert response.status_code == 400
    assert "private-" not in response.text
    assert seen == []


@pytest.mark.parametrize("fmt,mime,animated", [
    ("PNG", "image/jpeg", False), ("GIF", "image/gif", False),
    ("BMP", "image/bmp", False), ("PNG", "image/png", True),
])
def test_unsupported_or_animated_images_are_rejected(api, fmt, mime, animated):
    _, client, seen = api
    response = post(client, images=[("image", ("reference", picture(fmt, animated=animated), mime))])
    assert response.status_code == 400
    assert seen == []


@pytest.mark.parametrize("raw", [b"", b"private-corrupt-image", b"<svg xmlns='http://www.w3.org/2000/svg'/>"])
def test_untrusted_image_bytes_are_rejected(api, raw):
    _, client, seen = api
    response = post(client, images=[("image", ("secret-name.png", raw, "image/png"))])
    assert response.status_code == 400
    assert "secret-name" not in response.text and "private-corrupt" not in response.text
    assert seen == []


@pytest.mark.parametrize("raw,mime,reason,message,conclusion", [
    (b"private-corrupt-image", "image/png", "decode_failed",
     "Reference image 1 could not be decoded. Upload a valid PNG, JPEG or WebP file.", "参考图解码失败"),
    (picture("GIF"), "image/gif", "unsupported_format",
     "Reference image 1 has an unsupported format (image/gif). Use PNG, JPEG or WebP.", "参考图格式不受支持"),
    (picture(), "image/x-private-marker", "mime_mismatch",
     "Reference image 1 has a MIME type mismatch (declared unrecognized MIME type, detected image/png).",
     "参考图的声明类型与文件格式不一致"),
    (b"", "image/png", "empty_file", "Reference image 1 is empty.", "参考图文件为空"),
])
def test_reference_failure_reason_is_only_in_private_archive(
        monkeypatch, tmp_path, caplog, raw, mime, reason, message, conclusion):
    monkeypatch.setenv("CGIMG_IMAGE_EVENT_LOG_DIR", str(tmp_path))
    caplog.set_level("INFO", logger="uvicorn.error")
    app = create_app(KEY)
    with TestClient(app) as client:
        response = post(client, images=[("image", ("private-name.png", raw, mime))])
    assert response.status_code == 400
    assert response.json()["error"] == {"code": "invalid_request", "type": "invalid_request_error",
                                         "param": "image", "message": message}
    archive = (tmp_path / "errors.jsonl").read_text()
    upload, result = map(json.loads, archive.splitlines())
    assert upload["event"] == "image_edit_upload_timing" and upload["reference_failure"] == reason
    assert result["event"] == "image_request_result" and "reference_failure" not in result
    assert conclusion in report(tmp_path, case_id=upload["case_id"])["diagnosis"]["conclusion"]
    assert "reference_failure" not in caplog.text
    for private in ("private-name", "private-corrupt-image", "image/x-private-marker"):
        assert private not in archive and private not in caplog.text


@pytest.mark.parametrize("limit,value,count,status", [
    ("MAX_REFERENCE_BYTES", 20, 1, 413), ("MAX_REFERENCE_TOTAL_BYTES", 100, 2, 413),
    ("MAX_MULTIPART_BYTES", 20, 1, 413), ("MAX_REFERENCE_PIXELS", 15, 1, 400),
    ("MAX_REFERENCE_TOTAL_PIXELS", 20, 2, 400),
])
def test_upload_resources_are_bounded(api, monkeypatch, limit, value, count, status):
    monkeypatch.setattr(http_edits, limit, value)
    _, client, seen = api
    response = post(client, images=[("image", ("a.png", picture(), "image/png"))] * count)
    assert response.status_code == status
    assert seen == []


def test_authentication_and_json_edits_rejection(api):
    _, client, seen = api
    assert post(client, fields={"stream": "true"}, headers={}).status_code == 401
    assert client.post("/v2/images/edits", headers=HEADERS, json={"prompt": "edit", "image": "https://invalid.test/a"}).status_code == 400
    assert seen == []


def test_generations_cannot_accept_internal_references(api):
    _, client, seen = api
    response = client.post("/v2/images/generations", headers=HEADERS,
                           json={"prompt": "edit", "reference_images": ["data:image/png;base64,aA=="]})
    assert response.status_code == 400
    assert seen == []


@pytest.mark.parametrize("reference", ["/tmp/private.png", "https://invalid.test/a", "data:image/svg+xml;base64,aA==", "data:image/png;base64,invalid!"])
def test_internal_payload_cannot_become_a_path_or_url(reference):
    with pytest.raises(ValidationError):
        ImageEditRequest(prompt="edit", reference_images=[reference])


@pytest.mark.parametrize("stream", ["false", "true"])
@pytest.mark.parametrize("error,status", [(CapacityError("private-account"), 429), (RuntimeError("secret-token"), 502),
                                          (NoAccountsConfigured(), 503), (RequestDeadlineExceeded(), 504)])
def test_dispatch_failures_share_generation_error_contract(api, error, status, stream):
    app, client, _ = api
    def fail(_):
        raise error
    app.state.generate = fail
    response = post(client, fields={"stream": stream})
    assert response.status_code == status
    assert response.headers["content-type"] == "application/json"
    assert "private-account" not in response.text and "secret-token" not in response.text


@pytest.mark.parametrize("truncated", [False, True])
def test_spooled_uploads_close_on_success_and_incomplete_multipart(api, monkeypatch, truncated):
    _, client, seen = api
    parsed = []
    class TrackingParser(http_edits._EditMultipartParser):
        spool_max_size = 8
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            parsed.append(self)
    monkeypatch.setattr(http_edits, "_EditMultipartParser", TrackingParser)
    body = (b'--boundary\r\nContent-Disposition: form-data; name="prompt"\r\n\r\nedit\r\n'
            b'--boundary\r\nContent-Disposition: form-data; name="image"; filename="ref.png"\r\n'
            b'Content-Type: image/png\r\n\r\n' + picture())
    if not truncated:
        body += b'\r\n--boundary--\r\n'
    response = client.post("/v2/images/edits", headers={**HEADERS, "Content-Type": "multipart/form-data; boundary=boundary"}, content=body)
    assert response.status_code == (400 if truncated else 200)
    assert bool(seen) is not truncated
    assert parsed[0]._files_to_close_on_error
    assert all(file.closed for file in parsed[0]._files_to_close_on_error)
