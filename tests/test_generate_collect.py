"""Unit tests for generate._collect_saved (the n-cap save loop, issue #5)."""
import base64
from contextvars import Context
import zlib
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from cgimg.branding import deck as branding
from cgimg.engine import decks, generate
from cgimg.engine.image_output import LocalImageError
from services.protocol import conversation
from tests.image_samples import png_bytes


class _Out:
    """Minimal stand-in for the vendored ImageOutput (.kind/.data/.text)."""

    def __init__(self, kind, data=None, text=None):
        self.kind = kind
        self.data = data or []
        self.text = text


def _b64(data=None) -> str:
    return base64.b64encode(png_bytes() if data is None else data).decode()


def test_collect_saved_caps_at_n(tmp_path):
    # Backend returns 2 variants but n=1 -> only 1 file saved (the #5 bug).
    out = _Out("result", data=[{"b64_json": _b64()}, {"b64_json": _b64()}])
    saved, _ = generate._collect_saved([out], n=1, out_dir=str(tmp_path))
    assert len(saved) == 1


def test_collect_saved_skips_empty_and_keeps_message(tmp_path):
    outputs = [
        _Out("message", text="working"),
        _Out("result", data=[{"b64_json": ""}, {"b64_json": _b64()}]),
    ]
    saved, message = generate._collect_saved(outputs, n=5, out_dir=str(tmp_path))
    assert len(saved) == 1        # blank b64 skipped, real one saved
    assert message == "working"   # last message surfaced for error reporting


def test_save_native_images_as_png_with_matching_format_and_order(tmp_path):
    jpeg, png = BytesIO(), BytesIO()
    Image.new("CMYK", (24, 18), (0, 255, 255, 0)).save(jpeg, format="JPEG")
    Image.new("RGBA", (11, 17), (0, 0, 255, 127)).save(png, format="PNG")
    data = [{"b64_json": base64.b64encode(source.getvalue()).decode()} for source in (jpeg, png)]

    saved, _ = generate._collect_saved([_Out("result", data=data)], n=2, out_dir=str(tmp_path))

    assert [Path(path).suffix for path in saved] == [".png", ".png"]
    with Image.open(saved[0]) as first, Image.open(saved[1]) as second:
        assert (first.format, first.size) == ("PNG", (24, 18))
        assert (second.format, second.size) == ("PNG", (11, 17))
        assert second.getpixel((0, 0)) == (0, 0, 255, 127)
    assert Path(saved[1]).read_bytes() == png.getvalue()


def _result(*images):
    return _Out("result", data=[{"b64_json": _b64(data)} for data in images])


@pytest.mark.parametrize("damage", ["signature", "missing_crc", "wrong_crc", "extra_end", "idat_crc", "pixels"])
def test_damaged_png_is_never_saved(tmp_path, damage):
    data = png_bytes()
    if damage == "signature":
        data = data[:8]
    elif damage == "missing_crc":
        data = data[:-1]
    elif damage in {"wrong_crc", "extra_end"}:
        data = data[:-1] + b"!" + (data[-12:] if damage == "extra_end" else b"")
    else:
        chunk = data.index(b"IDAT")
        crc = chunk + 4 + int.from_bytes(data[chunk-4:chunk])
        data = data[:chunk+4] + b"\0" + data[chunk+5:]
        if damage == "pixels":
            data = data[:crc] + zlib.crc32(data[chunk:crc]).to_bytes(4) + data[crc+4:]
            with Image.open(BytesIO(data)) as img:
                img.verify()
            with Image.open(BytesIO(data)) as img, pytest.raises(OSError):
                img.load()
    with pytest.raises(LocalImageError) as error:
        generate._collect_saved([_result(data)], 1, str(tmp_path))
    assert error.value.__cause__ is not None
    assert not list(tmp_path.iterdir())


def test_malformed_base64_is_an_output_error(tmp_path):
    with pytest.raises(LocalImageError) as error:
        generate._collect_saved([_Out("result", data=[{"b64_json": "!!!" + _b64()}])], 1, str(tmp_path))
    assert isinstance(error.value.__cause__, ValueError)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("limit", [1, 2])
def test_stop_after_limit_or_keep_prior_image_when_next_fails(tmp_path, limit):
    def stream():
        yield _result(png_bytes(), png_bytes()[:8])
        pytest.fail("unexpected read past the result")

    if limit == 1:
        paths, _ = generate._collect_saved(stream(), limit, str(tmp_path))
        assert list(tmp_path.iterdir()) == [Path(paths[0])]
    else:
        with pytest.raises(LocalImageError):
            generate._collect_saved(stream(), limit, str(tmp_path))
    assert [path.read_bytes() for path in tmp_path.iterdir()] == [png_bytes()]


@pytest.mark.parametrize("kind", ["plain", "branded", "styled"])
def test_decks_never_retry_corrupt_image(tmp_path, monkeypatch, kind):
    calls = []

    def failed(*args, **kwargs):
        calls.append(True)
        return generate._collect_saved([_result(png_bytes()[:8])], 1, str(tmp_path))[0]

    module = decks if kind == "plain" else branding
    monkeypatch.setattr(module, "generate_image", failed)
    monkeypatch.setattr(module, "pool_exhausted_reset", lambda: pytest.fail("unexpected quota check"))
    monkeypatch.setattr(branding, "enhance_prompt", lambda prompt, **kw: prompt)
    monkeypatch.setattr(branding, "extract_brand_colors", lambda path: [])
    run, args = {"plain": (decks.build_slide_deck, ()), "branded": (branding.branded_deck, ("logo",)),
                 "styled": (branding.styled_deck, ("ref",))}[kind]
    with pytest.raises(LocalImageError):
        run(*args, ["slide"], out_dir=str(tmp_path), out_pptx=str(tmp_path / "deck.pptx"))
    assert calls == [True] and not list(tmp_path.iterdir())


def test_formatter_does_not_cache_unvalidated_outputs(tmp_path, monkeypatch):
    cached = []
    monkeypatch.setattr(conversation.image_storage_service, "save", lambda *args: cached.append(True) or
                        type("Item", (), {"url": "cache"})())

    def stream(request):
        blank = [{"b64_json": "  "}, {"b64_json": None}]
        assert not conversation.format_image_result(blank, "p", "b64_json")["data"]
        Context().run(conversation.format_image_result, _result(png_bytes()).data, "p", "b64_json")
        assert cached == [True]
        cached.clear()
        items = _result(png_bytes()[:8]).data
        data = conversation.format_image_result(blank + items, request.prompt, request.response_format, request.base_url)
        assert [row["b64_json"] for row in data["data"]] == [items[0]["b64_json"]]
        yield _Out("result", data=data["data"])

    monkeypatch.setattr(generate, "stream_image_outputs_with_pool", stream)
    with pytest.raises(LocalImageError):
        generate.generate_image("slide", out_dir=str(tmp_path), enhance=False)
    assert not cached and not list(tmp_path.iterdir())
    conversation.format_image_result(_result(png_bytes()).data, "p", "b64_json")
    assert cached == [True]  # Unrelated vendor calls keep the original behavior.


def test_filename_collision_preserves_existing_file(tmp_path, monkeypatch):
    monkeypatch.setattr(generate.time, "time_ns", lambda: 5)
    old = tmp_path / "img-5-0.png"
    old.write_bytes(b"existing")
    with pytest.raises(LocalImageError) as error:
        generate._collect_saved([_result(png_bytes())], 1, str(tmp_path))
    assert isinstance(error.value.__cause__, FileExistsError)
    assert old.read_bytes() == b"existing"


@pytest.mark.parametrize("failure", ["write", "short_write", "close"])
def test_failed_output_removes_just_the_new_file(monkeypatch, tmp_path, failure):
    old = tmp_path / "old.png"
    old.write_bytes(b"existing")
    original = Path.open

    class BrokenOutput:
        def __init__(self, path, mode):
            self.file = original(path, mode)

        def __enter__(self):
            return self

        def write(self, data):
            if failure == "write":
                raise OSError("write")
            return self.file.write(data[:2] if failure == "short_write" else data)

        def __exit__(self, *args):
            self.file.close()
            if failure == "close":
                raise OSError("close")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", lambda path, mode: BrokenOutput(path, mode))
        with pytest.raises(LocalImageError) as error:
            generate._collect_saved([_result(png_bytes())], 1, str(tmp_path))
    assert isinstance(error.value.__cause__, OSError)
    assert list(tmp_path.iterdir()) == [old] and old.read_bytes() == b"existing"
