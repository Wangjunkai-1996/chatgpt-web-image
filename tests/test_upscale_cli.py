"""CLI/MCP super-resolution wiring and local file recovery."""
import base64
import io
from types import SimpleNamespace

from PIL import Image
import pytest

from cgimg import cli, server, super_resolution
from cgimg.branding import deck
from cgimg.engine import generate


def double(image):
    return image.resize((image.width * 2, image.height * 2))


def test_offline_upscale_honors_orientation_and_protects_existing_output(tmp_path, monkeypatch):
    original = tmp_path / "photo.jpg"
    exif = Image.Exif()
    exif[274] = 6
    Image.new("RGB", (12, 8)).save(original, exif=exif)
    monkeypatch.setattr(super_resolution, "upscale_image", double)
    assert cli.main(["upscale", str(original)]) == 0
    output = tmp_path / "photo-2x.png"
    with Image.open(output) as image:
        assert image.size == (16, 24)
    content = output.read_bytes()
    with pytest.raises(SystemExit, match="File exists"):
        cli.main(["upscale", str(output), "--out", str(output)])
    assert output.read_bytes() == content


def test_mcp_generation_and_failed_local_inference_keep_native_image(tmp_path, monkeypatch):
    buffer = io.BytesIO()
    Image.new("RGB", (13, 17)).save(buffer, format="PNG")
    output = SimpleNamespace(kind="result", data=[{"b64_json": base64.b64encode(buffer.getvalue()).decode()}])
    monkeypatch.setattr(generate, "stream_image_outputs_with_pool", lambda request: [output])
    monkeypatch.setattr(super_resolution, "ensure_upscale_ready", lambda: None)
    monkeypatch.setattr(super_resolution, "upscale_image", double)
    paths = server.generate_image("example", aspect="2048x1024", enhance=False,
                                  out_dir=str(tmp_path), upscale=True)["paths"]
    with Image.open(paths[0]) as enhanced:
        assert enhanced.size == (26, 34)

    def fail(image):
        raise super_resolution.SuperResolutionError("out of memory")

    monkeypatch.setattr(super_resolution, "upscale_image", fail)
    with pytest.raises(super_resolution.SuperResolutionError, match="Native image saved at") as err:
        server.generate_image("example", aspect="2048x1024", enhance=False,
                              out_dir=str(tmp_path), upscale=True)
    native, = [p for p in tmp_path.iterdir() if str(p) not in paths]
    assert str(native) in str(err.value)
    assert native.read_bytes() == buffer.getvalue()


def test_styled_deck_local_errors_do_not_retry_generation(monkeypatch, tmp_path):
    calls = []

    def fail_generate(prompt, **options):
        calls.append(options["upscale"])
        raise super_resolution.SuperResolutionError("out of memory")

    monkeypatch.setattr(deck, "generate_image", fail_generate)
    monkeypatch.setattr(deck, "ensure_upscale_ready", lambda: None)
    monkeypatch.setattr(deck, "extract_brand_colors", lambda ref: [])
    monkeypatch.setattr(deck, "enhance_prompt", lambda prompt, **options: prompt)
    with pytest.raises(super_resolution.SuperResolutionError, match="out of memory"):
        cli.main(["styled", "ref.png", "--prompts", "slide", "--out-dir", str(tmp_path), "--upscale"])
    assert calls == [True]
