"""Validate complete images and preserve animation bytes without upstream calls."""
import base64
from concurrent.futures import ThreadPoolExecutor
import fcntl
import io
from threading import Event

import pytest
from PIL import Image

from cgimg import http_image_output as output, http_upscale_slots


def image_bytes(fmt="PNG", frames=1, duration=None):
    images = [Image.new("RGB", (8, 6), color=(index * 40, 45, 78))
              for index in range(frames)]
    buffer = io.BytesIO()
    options = {}
    if frames > 1:
        options = {"save_all": True, "append_images": images[1:],
                   "duration": duration if duration is not None else [70 + index * 30 for index in range(frames)],
                   "loop": 3, "disposal": 2}
    images[0].save(buffer, format=fmt, **options)
    return buffer.getvalue()


def check(raw, fmt, **options):
    encoded = base64.b64encode(raw).decode("ascii")
    return output.checked_image(encoded, fmt, **options)


@pytest.mark.parametrize("convert_static", [False, True])
def test_gif_keeps_every_frame_duration_loop_and_original_bytes(convert_static):
    raw = image_bytes("GIF", frames=3)
    actual = base64.b64decode(check(raw, "gif", frame_count=3,
                                   convert_static=convert_static))
    assert actual == raw
    with Image.open(io.BytesIO(actual)) as image:
        assert image.format == "GIF"
        assert image.n_frames == 3
        assert image.info["loop"] == 3
        for index, duration in enumerate([70, 100, 130]):
            image.seek(index)
            image.load()
            assert image.info["duration"] == duration
            assert image.disposal_method == 2
            assert image.convert("RGB").getpixel((0, 0)) == (index * 40, 45, 78)


def test_requested_frame_duration_keeps_exact_original_bytes():
    raw = image_bytes("GIF", frames=3, duration=110)
    assert base64.b64decode(check(raw, "gif", frame_count=3, frame_duration_ms=110)) == raw


@pytest.mark.parametrize("durations", [[100, 110], [110, 100], [0, 0]])
def test_every_frame_must_match_the_requested_duration(durations):
    with pytest.raises(ValueError, match="frame duration"):
        check(image_bytes("GIF", frames=2, duration=durations), "gif", frame_duration_ms=110)


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "WEBP"])
def test_static_format_is_verified_and_preserved(fmt):
    raw = image_bytes(fmt)
    assert base64.b64decode(check(raw, fmt.lower())) == raw


@pytest.mark.parametrize("fmt", ["png", "jpeg", "webp"])
def test_legacy_static_images_use_the_requested_format(fmt):
    encoded = base64.b64encode(image_bytes()).decode("ascii")
    actual = output.checked_image(encoded, fmt, convert_static=True)
    with Image.open(io.BytesIO(base64.b64decode(actual))) as image:
        image.load()
        assert image.format == fmt.upper()
        assert image.size == (8, 6)


@pytest.mark.parametrize("fmt", ["png", "jpeg", "webp"])
def test_resize_preserves_alpha_without_adding_margins(fmt):
    buffer = io.BytesIO()
    Image.new("RGBA", (16, 8), (0, 0, 0, 128)).save(buffer, format="PNG")
    result = check(buffer.getvalue(), fmt, convert_static=True, target_size=(32, 32))
    with Image.open(io.BytesIO(base64.b64decode(result))) as image:
        assert image.format == fmt.upper()
        assert image.size == (32, 32)
        if fmt == "jpeg":
            assert image.getextrema() == ((127, 127),) * 3
        else:
            assert image.getchannel("A").getextrema() == (128, 128)


@pytest.mark.parametrize("portrait", [False, True])
def test_explicit_size_center_crops_four_three_to_three_two(portrait):
    source = Image.new("RGB", (144, 108), "red")
    # A centered 3:2 crop removes six rows from each end, including both red bands.
    source.paste("blue", (0, 3, 144, 105))
    target = (1536, 1024)
    if portrait:
        source = source.transpose(Image.Transpose.TRANSPOSE)
        target = target[::-1]
    fitted = output._fit_static_image(source, target, "PNG", False)
    assert fitted.size == target
    assert fitted.getextrema() == ((0, 0), (0, 0), (255, 255))


@pytest.mark.parametrize("fmt,target", [("png", (6, 12)), ("jpeg", None)])
def test_static_output_applies_exif_orientation(fmt, target):
    image = Image.new("RGB", (12, 6), "black")
    image.getexif()[274] = 6
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", exif=image.getexif())
    metadata = {}
    result = check(buffer.getvalue(), fmt, convert_static=True, target_size=target, output_metadata=metadata)
    assert metadata == {"size": "6x12", "output_format": fmt}
    with Image.open(io.BytesIO(base64.b64decode(result))) as image:
        assert image.size == (6, 12)
        assert image.getextrema() == ((0, 0), (0, 0), (0, 0))
        assert image.getexif().get(274, 1) == 1


def test_native_size_jpeg_composites_alpha_on_white():
    source = Image.new("RGBA", (32, 16), (0, 0, 0, 0))
    source.paste((0, 0, 0, 128), (16, 0, 32, 16))
    buffer = io.BytesIO()
    source.save(buffer, format="PNG")
    result = check(buffer.getvalue(), "jpeg", convert_static=True)
    with Image.open(io.BytesIO(base64.b64decode(result))) as image:
        assert image.size == source.size
        assert image.getpixel((8, 8)) == (255, 255, 255)
        assert image.getpixel((24, 8)) == (127, 127, 127)


def test_native_cmyk_jpeg_converts_to_default_png():
    buffer = io.BytesIO()
    Image.new("CMYK", (12, 6), (0, 255, 255, 0)).save(buffer, format="JPEG")
    result = check(buffer.getvalue(), "png", convert_static=True)
    with Image.open(io.BytesIO(base64.b64decode(result))) as image:
        assert (image.format, image.mode, image.size) == ("PNG", "RGB", (12, 6))
        assert image.getpixel((0, 0)) == (255, 0, 0)


def test_target_has_its_own_pixel_limit(monkeypatch):
    monkeypatch.setattr(output, "MAX_IMAGE_PIXELS", 48)
    with pytest.raises(ValueError, match="target image exceeds adapter pixel limit"):
        check(image_bytes(), "png", convert_static=True, target_size=(9, 6))


@pytest.mark.parametrize("target,expected,model_input", [
    (None, (16, 12), (8, 6)), ((30, 30), (30, 30), (6, 6)),
    ((8, 8), (8, 8), (6, 6)), ((6, 6), (6, 6), None), ((16, 8), (16, 8), (8, 4)),
])
def test_super_resolution_crops_before_enlargement(monkeypatch, target, expected, model_input):
    calls = []

    def upscale(image, fitted_size):
        calls.append((image.size, fitted_size))
        return Image.new("RGB", fitted_size, "red")

    monkeypatch.setattr(output.super_resolution, "upscale_to_fit", upscale)
    metadata = {}
    actual = check(image_bytes(), "png", convert_static=True, target_size=target, upscale=True,
                   output_metadata=metadata)
    assert metadata == {"size": f"{expected[0]}x{expected[1]}", "output_format": "png"}
    with Image.open(io.BytesIO(base64.b64decode(actual))) as image:
        assert image.size == expected
        color = (255, 0, 0) if model_input else (0, 45, 78)
        assert image.getextrema() == tuple((v, v) for v in color)
    assert calls == ([(model_input, expected)] if model_input else [])


def test_only_actual_enlargement_waits_for_inference_slot(monkeypatch, tmp_path):
    attempted = Event()
    flock = fcntl.flock
    monkeypatch.setattr(http_upscale_slots, "_LOCK_DIR", tmp_path)
    monkeypatch.setenv("CGIMG_UPSCALE_CONCURRENCY", "1")

    def observe_lock(handle, mode):
        attempted.set()
        flock(handle, mode)

    monkeypatch.setattr(fcntl, "flock", observe_lock)
    monkeypatch.setattr(output.super_resolution, "upscale_to_fit", lambda image, size: image.resize(size))
    with (tmp_path / "slot-0.lock").open("a+b") as held, ThreadPoolExecutor(1) as workers:
        flock(held, fcntl.LOCK_EX)
        try:
            pending = workers.submit(check, image_bytes(), "png", convert_static=True,
                                     target_size=(16, 12), upscale=True)
            assert attempted.wait(2) and not pending.done()
            assert check(image_bytes(), "png", convert_static=True, target_size=(4, 3), upscale=True)
        finally:
            flock(held, fcntl.LOCK_UN)
        assert pending.result(timeout=2)


@pytest.mark.parametrize("raw,fmt,frames", [
    (image_bytes("PNG"), "gif", None),
    (image_bytes("JPEG"), "png", None),
    (image_bytes("GIF"), "gif", None),
    (image_bytes("GIF", 2), "gif", 3),
    (image_bytes("GIF", 3)[:-1], "gif", 3),
    (image_bytes("GIF", 3)[:70] + b";", "gif", 3),
    (image_bytes("PNG")[:45], "png", None),
    (b"not an image", "png", None),
])
def test_corrupt_mislabeled_or_incomplete_animation_is_rejected(raw, fmt, frames):
    with pytest.raises(Exception):
        check(raw, fmt, frame_count=frames)


def test_animated_gif_is_never_silently_flattened_to_png():
    encoded = base64.b64encode(image_bytes("GIF", 2)).decode("ascii")
    with pytest.raises(ValueError, match="animated output"):
        output.checked_image(encoded, "png", convert_static=True)


@pytest.mark.parametrize("fmt,frames", [("PNG", 1), ("WEBP", 2)])
def test_gif_must_be_actual_gif_even_when_static_conversion_is_enabled(fmt, frames):
    with pytest.raises(ValueError, match="image format"):
        check(image_bytes(fmt, frames), "gif", convert_static=True)


@pytest.mark.parametrize("constant,limit,fmt,frames,error", [
    ("MAX_IMAGE_BYTES", 15, "PNG", 1, "encoded size"),
    ("MAX_IMAGE_PIXELS", 47, "PNG", 1, "pixel"),
    ("MAX_GIF_PIXELS", 95, "GIF", 2, "pixel"),
    ("MAX_GIF_FRAMES", 2, "GIF", 3, "frame"),
])
def test_resource_limits_are_checked_before_acceptance(monkeypatch, constant, limit,
                                                     fmt, frames, error):
    monkeypatch.setattr(output, constant, limit)
    with pytest.raises(ValueError, match=error):
        check(image_bytes(fmt, frames), fmt.lower())
