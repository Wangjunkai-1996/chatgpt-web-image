"""Bounded image validation that preserves complete animation bytes."""
from __future__ import annotations

import base64
import io
import time

from PIL import Image, ImageOps

from cgimg.http_image_models import MAX_GIF_FRAMES, MAX_GIF_PIXELS
from cgimg import http_diagnostics as diag, super_resolution
from cgimg.http_upscale_slots import inference_slot

MAX_IMAGE_BYTES = 64 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
_FORMATS = {"png": "PNG", "jpeg": "JPEG", "webp": "WEBP", "gif": "GIF"}


class InvalidImageOutput(ValueError):
    """An upstream result cannot be returned as a valid image."""


def _fit_static_image(image: Image.Image, target_size: tuple[int, int] | None,
                      expected: str, upscale: bool, trace=None) -> Image.Image:
    ImageOps.exif_transpose(image, in_place=True)
    transparent = ("A" in image.getbands() or "transparency" in image.info
                   or image.palette is not None and image.palette.mode == "RGBA")
    flatten = transparent and expected == "JPEG"
    if target_size is None:
        if not upscale and not flatten:
            return image
        target_size = (image.width * 2, image.height * 2) if upscale else image.size
    width, height = target_size
    if min(width, height) < 1 or width * height > MAX_IMAGE_PIXELS:
        if upscale:
            raise super_resolution.SuperResolutionError("Upscaled image exceeds adapter pixel limit")
        raise ValueError("target image exceeds adapter pixel limit")
    if image.size == target_size and image.mode in ("RGB", "RGBA") and not flatten:
        return image

    mode = "RGBA" if transparent else "RGB"
    if image.mode != mode:
        image = image.convert(mode)
    if upscale and (width > image.width or height > image.height):
        # Crop before inference so even a panoramic target needs only a bounded canvas.
        scale = max(width / image.width, height / image.height)
        crop_width = max(1, round(width / scale))
        crop_height = max(1, round(height / scale))
        if image.size != (crop_width, crop_height):
            left = (image.width - crop_width) // 2
            top = (image.height - crop_height) // 2
            image = image.crop((left, top, left + crop_width, top + crop_height))
        with inference_slot(trace):
            with diag.measure(trace, "upscale"):
                try:
                    image = super_resolution.upscale_to_fit(image, target_size)
                finally:
                    super_resolution.release_upscale_session()
    elif image.size != target_size:
        image = ImageOps.fit(image, target_size, method=Image.Resampling.LANCZOS)
    if not flatten:
        return image

    canvas = Image.new("RGB", target_size, "white")
    canvas.paste(image, mask=image.getchannel("A"))
    return canvas


def checked_image(encoded: str, output_format: str, *, convert_static: bool = False, upscale: bool = False,
                  target_size: tuple[int, int] | None = None,
                  frame_count: int | None = None, frame_duration_ms: int | None = None,
                  trace=None, on_validated=None, output_metadata: dict[str, str] | None = None) -> str:
    """Validate the result and optionally report its delivered format and canvas."""
    started = time.monotonic()
    if output_format not in _FORMATS:
        raise ValueError("unsupported output format")
    if not isinstance(encoded, str) or len(encoded) > ((MAX_IMAGE_BYTES + 2) // 3) * 4:
        raise ValueError("image exceeds adapter encoded size limit")
    raw = base64.b64decode(encoded, validate=True)
    if not raw or len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("image exceeds adapter encoded size limit")
    expected = _FORMATS[output_format]
    with Image.open(io.BytesIO(raw)) as image:
        require_format = not convert_static or output_format == "gif"
        if image.format not in _FORMATS.values() or require_format and image.format != expected:
            raise ValueError("image format does not match the requested output")
        if image.format == "GIF" and not raw.endswith(b";"):
            raise ValueError("incomplete GIF output")
        image.verify()

    with Image.open(io.BytesIO(raw)) as image:
        width, height = image.size
        frames = total_pixels = 0
        for index in range(MAX_GIF_FRAMES + 1):
            try:
                image.seek(index)
            except EOFError:
                break
            if index == MAX_GIF_FRAMES:
                raise ValueError("image exceeds adapter frame limit")
            pixels = image.width * image.height
            total_pixels += pixels
            if pixels > MAX_IMAGE_PIXELS or total_pixels > MAX_GIF_PIXELS:
                raise ValueError("image exceeds adapter pixel limit")
            image.load()
            if (output_format == "gif" and frame_duration_ms is not None
                    and image.info.get("duration") != frame_duration_ms):
                raise ValueError("GIF output does not contain the requested frame duration")
            frames += 1
        if output_format == "gif":
            if frames < 2 or frame_count is not None and frames != frame_count:
                raise ValueError("GIF output does not contain the requested animation")
        elif frames != 1:
            raise ValueError("animated output requires GIF format")
        diag.timing(trace, "validate", time.monotonic() - started)
        if on_validated is not None:
            on_validated()
        if convert_static and output_format != "gif":
            image.seek(0)
            image = _fit_static_image(image, target_size, expected, upscale, trace)
            if image.mode == "CMYK" or (expected == "JPEG" and image.mode != "RGB"):
                image = image.convert("RGB")
            width, height = image.size
            with diag.measure(trace, "encode"):
                converted = io.BytesIO()
                image.save(converted, format=expected)
                if converted.tell() > MAX_IMAGE_BYTES:
                    raise ValueError("image exceeds adapter encoded size limit")
                encoded = base64.b64encode(converted.getvalue()).decode("ascii")
        if output_metadata is not None:
            output_metadata.update(size=f"{width}x{height}", output_format=output_format)
        return encoded
