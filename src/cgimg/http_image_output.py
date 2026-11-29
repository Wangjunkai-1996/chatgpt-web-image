"""Bounded image validation that preserves complete animation bytes."""
from __future__ import annotations

import base64
import io

from PIL import Image, ImageOps

from cgimg.http_image_models import MAX_GIF_FRAMES, MAX_GIF_PIXELS

MAX_IMAGE_BYTES = 64 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
_FORMATS = {"png": "PNG", "jpeg": "JPEG", "webp": "WEBP", "gif": "GIF"}


class InvalidImageOutput(ValueError):
    """An upstream result cannot be returned as a valid image."""


def _fit_static_image(image: Image.Image, target_size: tuple[int, int], expected: str) -> Image.Image:
    width, height = target_size
    if min(width, height) < 1 or width * height > MAX_IMAGE_PIXELS:
        raise ValueError("target image exceeds adapter pixel limit")
    ImageOps.exif_transpose(image, in_place=True)
    transparent = ("A" in image.getbands() or "transparency" in image.info
                   or image.palette is not None and image.palette.mode == "RGBA")
    flatten = transparent and expected == "JPEG"
    if image.size == target_size and image.mode in ("RGB", "RGBA") and not flatten:
        return image

    mode = "RGBA" if transparent else "RGB"
    if image.mode != mode:
        image = image.convert(mode)
    scale = min(width / image.width, height / image.height)
    fitted_width = max(1, round(image.width * scale))
    fitted_height = max(1, round(image.height * scale))
    if image.size != (fitted_width, fitted_height):
        image = image.resize((fitted_width, fitted_height), Image.Resampling.LANCZOS)
    if image.size == target_size and not flatten:
        return image

    if transparent and not flatten:
        canvas = Image.new("RGBA", target_size)
    else:
        canvas = Image.new("RGB", target_size, "white")
    offset = ((width - fitted_width) // 2, (height - fitted_height) // 2)
    canvas.paste(image, offset, image.getchannel("A") if flatten else None)
    return canvas


def checked_image(encoded: str, output_format: str, *, convert_static: bool = False,
                  target_size: tuple[int, int] | None = None,
                  frame_count: int | None = None, frame_duration_ms: int | None = None) -> str:
    """Validate images and optionally convert or resize static output."""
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
        if not convert_static or output_format == "gif":
            return encoded
        image.seek(0)
        converted = io.BytesIO()
        if target_size is not None:
            image = _fit_static_image(image, target_size, expected)
        if expected == "JPEG" and image.mode != "RGB":
            image = image.convert("RGB")
        image.save(converted, format=expected)
        if converted.tell() > MAX_IMAGE_BYTES:
            raise ValueError("image exceeds adapter encoded size limit")
        return base64.b64encode(converted.getvalue()).decode("ascii")
