"""Bounded multipart reference uploads for the private Images edit endpoint."""
from __future__ import annotations

import base64
import io
import re
import struct

import anyio.to_thread
from fastapi import HTTPException
from PIL import Image
from pydantic import ValidationError
from python_multipart.exceptions import MultipartParseError
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException

from cgimg.http_edit_multipart import _EditMultipartParser, _TooLarge
from cgimg.http_image_validation import BASE64_IMAGE_DATA, invalid_image_fields, invalid_image_request, safe_field_name

MAX_REFERENCE_IMAGES = 8
MAX_REFERENCE_BYTES = 32 * 1024 * 1024
MAX_REFERENCE_TOTAL_BYTES = 64 * 1024 * 1024
MAX_REFERENCE_PIXELS = 64_000_000
MAX_REFERENCE_TOTAL_PIXELS = 128_000_000
MAX_MULTIPART_BYTES = MAX_REFERENCE_TOTAL_BYTES + 1024 * 1024
_MIME_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}
_DIAGNOSTIC_MIME_TYPES = {**_MIME_TYPES, "GIF": "image/gif", "BMP": "image/bmp", "TIFF": "image/tiff",
                          "AVIF": "image/avif", "HEIF": "image/heif", "ICO": "image/x-icon"}
_INTEGER_FIELDS = {"n", "frame_count", "frame_duration_ms"}
_NOOP_FIELDS = {"background": "auto", "moderation": "auto", "input_fidelity": "auto"}


class _ReferenceImageError(HTTPException):
    def __init__(self, reason: str, message: str):
        super().__init__(400, {"code": "invalid_request", "param": "image", "message": message})
        self.reason = reason


def validate_reference_sources(images: tuple[str, ...]) -> tuple[str, ...]:
    """Reject paths/URLs again when an internal worker payload is deserialized."""
    prefixes = tuple(f"data:{mime};base64," for mime in _MIME_TYPES.values())
    total = 0
    for image in images:
        if not image.startswith(prefixes):
            raise ValueError("references must be validated image data URIs")
        offset = image.index(",") + 1
        length = len(image) - offset
        if not length or length % 4 or length > ((MAX_REFERENCE_BYTES + 2) // 3) * 4:
            raise ValueError("reference exceeds byte limit")
        if BASE64_IMAGE_DATA.fullmatch(image, offset) is None:
            raise ValueError("invalid reference encoding")
        size = length // 4 * 3 - (2 if image.endswith("==") else int(image.endswith("=")))
        total += size
        if size <= 0 or size > MAX_REFERENCE_BYTES or total > MAX_REFERENCE_TOTAL_BYTES:
            raise ValueError("references exceed byte limit")
    return images


def _reference_image(upload: UploadFile, number: int, remaining_pixels: int) -> tuple[str, int]:
    label = f"Reference image {number}"
    raw = upload.file.read(MAX_REFERENCE_BYTES + 1)
    if not raw:
        raise _ReferenceImageError("empty_file", f"{label} is empty.")
    if len(raw) > MAX_REFERENCE_BYTES:
        raise _TooLarge("reference upload exceeds byte limit")
    try:
        with Image.open(io.BytesIO(raw)) as image:
            mime = _MIME_TYPES.get(image.format)
            if mime is None:
                detected = _DIAGNOSTIC_MIME_TYPES.get(image.format, "unrecognized format")
                raise _ReferenceImageError("unsupported_format", f"{label} has an unsupported format ({detected}). Use PNG, JPEG or WebP.")
            if upload.content_type not in (None, "", "application/octet-stream", mime):
                declared = upload.content_type if upload.content_type in _DIAGNOSTIC_MIME_TYPES.values() else "unrecognized MIME type"
                raise _ReferenceImageError("mime_mismatch", f"{label} has a MIME type mismatch (declared {declared}, detected {mime}).")
            pixels = image.width * image.height
            if pixels > MAX_REFERENCE_PIXELS:
                raise _ReferenceImageError("image_pixel_limit", f"{label} exceeds the per-image limit of {MAX_REFERENCE_PIXELS} pixels.")
            if pixels > remaining_pixels:
                raise _ReferenceImageError("total_pixel_limit", f"{label} exceeds the combined limit of {MAX_REFERENCE_TOTAL_PIXELS} pixels.")
            if getattr(image, "n_frames", 1) != 1:
                raise _ReferenceImageError("animated_image", f"{label} is animated. Use a single-frame image.")
            image.verify()
        # Verify alone does not decode JPEG scan data or catch all truncated files.
        with Image.open(io.BytesIO(raw)) as image:
            image.load()
    except Image.DecompressionBombError:
        raise _ReferenceImageError("image_pixel_limit", f"{label} exceeds the per-image limit of {MAX_REFERENCE_PIXELS} pixels.") from None
    except (OSError, SyntaxError, ValueError, EOFError, struct.error):
        raise _ReferenceImageError("decode_failed", f"{label} could not be decoded. Upload a valid PNG, JPEG or WebP file.") from None
    return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii"), pixels


def _validated_request(form, request_type):
    fields, references, pixels = {}, [], 0
    allowed_fields = request_type.model_fields.keys() | _NOOP_FIELDS.keys()
    for name, value in form.multi_items():
        param = safe_field_name(name, allowed_fields)
        if isinstance(value, UploadFile):
            if name not in ("image", "image[]"):
                label = f"Upload field '{param}'" if param else "An upload field"
                raise invalid_image_request(f"{label} is unsupported. Upload reference files as image or image[].", param)
            reference, count = _reference_image(value, len(references) + 1, MAX_REFERENCE_TOTAL_PIXELS - pixels)
            references.append(reference)
            pixels += count
        else:
            if name in ("image", "image[]", "reference_images"):
                raise invalid_image_request(f"Field '{name}' requires a file upload using image or image[].", name)
            if name not in allowed_fields:
                label = f"Field '{param}'" if param else "An unrecognized field"
                raise invalid_image_request(f"{label} is unsupported for image edits.", param)
            if name in fields:
                raise invalid_image_request(f"Field '{name}' appears more than once. Supply it only once.", name)
            if name in _NOOP_FIELDS and value != _NOOP_FIELDS[name]:
                raise invalid_image_request(f"Field '{name}' only accepts '{_NOOP_FIELDS[name]}'.", name)
            if name in _INTEGER_FIELDS:
                if not re.fullmatch(r"[+-]?[0-9]+", value.strip()):
                    raise invalid_image_request(f"Field '{name}' requires an integer.", name)
                try:
                    value = int(value)
                except ValueError:
                    raise invalid_image_request(f"Field '{name}' exceeds the integer size limit.", name) from None
            elif name in ("stream", "upscale") and value in ("true", "false"):
                value = value == "true"
            elif name == "partial_images" and value == "0":
                value = 0
            fields[name] = value
    if not references:
        raise invalid_image_request("At least one reference image is required. Upload a file as image or image[].", "image")
    fields = {name: value for name, value in fields.items() if name not in _NOOP_FIELDS}
    return request_type.model_validate({**fields, "reference_images": tuple(references)})


async def read_edit_request(request, request_type):
    """Read only uploaded PNG/JPEG/WebP bytes, never remote image locations."""
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "multipart/form-data":
        raise HTTPException(400, {"code": "invalid_request", "message": "Image edits require multipart/form-data."})

    bytes_read = 0

    async def bounded_stream():
        nonlocal bytes_read
        async for chunk in request.stream():
            bytes_read += len(chunk)
            if bytes_read > MAX_MULTIPART_BYTES:
                raise _TooLarge("multipart request exceeds byte limit")
            yield chunk

    parser = _EditMultipartParser(request.headers, bounded_stream(), max_files=MAX_REFERENCE_IMAGES,
                                  max_fields=len(request_type.model_fields) + len(_NOOP_FIELDS), max_part_size=128_000,
                                  max_file_bytes=MAX_REFERENCE_BYTES, max_total_bytes=MAX_REFERENCE_TOTAL_BYTES)
    try:
        length = request.headers.get("content-length", "")
        if length.isdigit() and int(length) > MAX_MULTIPART_BYTES:
            raise _TooLarge("multipart request exceeds byte limit")
        form = await parser.parse()
        if not parser.complete:
            raise invalid_image_request("Incomplete multipart body. Include the closing boundary.")
        return await anyio.to_thread.run_sync(_validated_request, form, request_type)
    except _ReferenceImageError as exc:
        request.state.image_reference_failure = exc.reason
        raise
    except _TooLarge:
        raise HTTPException(413, {"code": "image_upload_too_large", "message": "Reference upload exceeds the size limit."}) from None
    except ValidationError as exc:
        raise invalid_image_fields(exc.errors(include_input=False), request_type.model_fields) from None
    except (MultiPartException, MultipartParseError, ValueError):
        if parser._current_files > parser.max_files:
            raise invalid_image_request(f"Too many uploaded files. Provide at most {MAX_REFERENCE_IMAGES} reference images.", "image") from None
        if parser._current_fields > parser.max_fields:
            raise invalid_image_request(f"Too many multipart fields. Supply at most {parser.max_fields} text fields.") from None
        raise invalid_image_request("Malformed multipart body. Check its boundary, part headers and field sizes.") from None
    except OSError:
        raise HTTPException(503, {"code": "upload_storage_unavailable", "message": "Reference upload storage is unavailable."}) from None
    finally:
        request.state.image_upload_bytes = bytes_read
        # Starlette closes these on MultiPartException only; also close on decode
        # errors, disconnects, cancellation, malformed parser data and success.
        for file in parser._files_to_close_on_error:
            file.close()
