"""Run local AI inference through the two gateway routes using a synthetic web result."""
import base64
import io
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from cgimg import http_generate, super_resolution
from cgimg.http_api import ImageRequest, create_app


@pytest.mark.parametrize("edit", [False, True])
def test_routes_run_the_local_model(monkeypatch, edit):
    key = "local-upscale-verification-key"
    headers = {"Authorization": f"Bearer {key}"}
    source = Image.new("RGBA", (32, 24), (80, 120, 240, 128))
    buffer = io.BytesIO()
    source.save(buffer, format="PNG")
    raw = buffer.getvalue()
    encoded = base64.b64encode(raw).decode("ascii")

    def web(request):
        assert bool(request.images) == edit
        yield SimpleNamespace(kind="result", data=[{"b64_json": encoded}])

    monkeypatch.setattr(http_generate, "stream_image_outputs_with_pool", web)
    app = create_app(key)
    app.state.accounts = lambda: [object()]
    app.state.generate = http_generate.generate_images
    with TestClient(app) as client:
        if edit:
            response = client.post("/v1/images/edits", headers=headers,
                                   data={"prompt": "Edit", "size": "96x96", "upscale": "true"},
                                   files={"image": ("reference.png", raw, "image/png")})
        else:
            response = client.post("/v1/images/generations", headers=headers, json={"prompt": "Draw", "upscale": True})
    assert response.status_code == 200
    data = response.json()["data"][0]["b64_json"]
    with Image.open(io.BytesIO(base64.b64decode(data))) as image:
        assert image.format == "PNG"
        assert image.size == ((96, 96) if edit else (64, 48))
        alpha = image.getchannel("A")
        assert alpha.getpixel((32, 24)) == 128
        assert alpha.getpixel((0, 0)) == (0 if edit else 128)


def test_missing_runtime_aborts_before_web_generation(monkeypatch):
    def missing():
        raise super_resolution.SuperResolutionError("Unavailable runtime")

    monkeypatch.setattr(super_resolution, "ensure_upscale_ready", missing)
    monkeypatch.setattr(http_generate, "stream_image_outputs_with_pool", lambda _: pytest.fail("submitted to web"))
    with pytest.raises(super_resolution.SuperResolutionError):
        http_generate.generate_images(ImageRequest(prompt="Draw", upscale=True))


@pytest.mark.parametrize("size,upscale,native,expected,uses_model", [
    ("1024x1024", None, (128, 128), (1024, 1024), False),
    ("1536x1024", None, (192, 128), (1536, 1024), False),
    ("2048x2048", None, (128, 128), (2048, 2048), False),
    ("2560x1440", None, (128, 72), (2560, 1440), False),
    ("1440x2560", None, (72, 128), (1440, 2560), False),
    ("4096x1024", None, (128, 32), (4096, 1024), False),
    ("2048x2049", None, (128, 128), (2048, 2049), True),
    ("3840x2160", None, (128, 72), (3840, 2160), True),
    ("2160x3840", None, (72, 128), (2160, 3840), True),
    ("3840x2160", None, (3840, 2160), (3840, 2160), False),
    ("3840x2160", False, (128, 72), (3840, 2160), False),
    ("64x64", None, (128, 72), (64, 64), False),
    ("2048x64", None, (256, 64), (2048, 64), False),
    ("auto", None, (128, 72), (128, 72), False),
    ("9:16", None, (72, 128), (72, 128), False),
])
def test_worker_decides_from_native_and_requested_dimensions(monkeypatch, size, upscale, native, expected, uses_model):
    calls = []

    def enlarge(image, fitted):
        calls.append(image.size)
        return image.resize(fitted)

    monkeypatch.setattr(super_resolution, "upscale_to_fit", enlarge)
    monkeypatch.setattr(super_resolution, "ensure_upscale_ready", lambda: pytest.fail("unnecessary model preload"))
    buffer = io.BytesIO()
    Image.new("RGB", native).save(buffer, format="PNG")
    result = SimpleNamespace(kind="result", data=[{"b64_json": base64.b64encode(buffer.getvalue()).decode()}])
    monkeypatch.setattr(http_generate, "stream_image_outputs_with_pool", lambda request: [result])
    options = {} if upscale is None else {"upscale": upscale}
    payload = ImageRequest(prompt="Draw", size=size, **options)
    worker_payload = ImageRequest.model_validate_json(payload.model_copy(update={"n": 1}).model_dump_json())
    data = http_generate.generate_images(worker_payload)
    assert calls == ([native] if uses_model else [])
    with Image.open(io.BytesIO(base64.b64decode(data[0]["b64_json"]))) as image:
        assert image.size == expected
