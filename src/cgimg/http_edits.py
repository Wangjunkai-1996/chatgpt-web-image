"""Bounded multipart reference uploads for the private Images edit endpoint."""
from __future__ import annotations

import base64
import io
import re

import anyio.to_thread
from fastapi import HTTPException
from PIL import Image
from pydantic import ValidationError
from python_multipart import MultipartParser
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header
from starlette.datastructures import FormData, UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

MAX_REFERENCE_IMAGES = 8
MAX_REFERENCE_BYTES = 32 * 1024 * 1024
MAX_REFERENCE_TOTAL_BYTES = 64 * 1024 * 1024
MAX_REFERENCE_PIXELS = 64_000_000
MAX_REFERENCE_TOTAL_PIXELS = 128_000_000
MAX_MULTIPART_BYTES = MAX_REFERENCE_TOTAL_BYTES + 1024 * 1024
_MIME_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}
_INTEGER_FIELDS = {"n", "frame_count", "frame_duration_ms"}
_NOOP_FIELDS = {"background": "auto", "moderation": "auto"}
_BASE64 = re.compile(r"[A-Za-z0-9+/]+={0,2}")


class _TooLarge(MultiPartException):
    pass


class _EditMultipartParser(MultiPartParser):
    """Keep Starlette's spooled files while bounding file data during parsing."""

    complete = False
    _total_bytes = 0

    def on_part_begin(self):
        super().on_part_begin()
        self._part_bytes = self._header_bytes = 0

    def on_header_field(self, data, start, end):
        self._header_bytes += end - start
        if self._header_bytes > 8192:
            raise MultiPartException("multipart headers exceed limit")
        super().on_header_field(data, start, end)

    def on_header_value(self, data, start, end):
        self._header_bytes += end - start
        if self._header_bytes > 8192:
            raise MultiPartException("multipart headers exceed limit")
        super().on_header_value(data, start, end)

    def on_part_data(self, data, start, end):
        if self._current_part.file is not None:
            self._part_bytes += end - start
            self._total_bytes += end - start
            if self._part_bytes > MAX_REFERENCE_BYTES or self._total_bytes > MAX_REFERENCE_TOTAL_BYTES:
                raise _TooLarge("reference upload exceeds byte limit")
        super().on_part_data(data, start, end)

    def on_end(self):
        self.complete = True
        super().on_end()

    async def parse(self):
        _, options = parse_options_header(self.headers["content-type"])
        boundary = options.get(b"boundary", b"")
        if not 1 <= len(boundary) <= 200:
            raise MultiPartException("invalid multipart boundary")
        self._charset = options.get(b"charset", b"utf-8").decode("latin-1")
        names = ("on_part_begin", "on_part_data", "on_part_end", "on_header_field",
                 "on_header_value", "on_header_end", "on_headers_finished", "on_end")
        parser = MultipartParser(boundary, {name: getattr(self, name) for name in names})
        async for chunk in self.stream:
            # Parsing large chunks and header callbacks must not block health/API
            # traffic. Retain Starlette's spooling and its part-count safeguards.
            await anyio.to_thread.run_sync(parser.write, chunk)
            for part, data in self._file_parts_to_write:
                await part.file.write(data)
            for part in self._file_parts_to_finish:
                await part.file.seek(0)
            self._file_parts_to_write.clear()
            self._file_parts_to_finish.clear()
        await anyio.to_thread.run_sync(parser.finalize)
        return FormData(self.items)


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
        if _BASE64.fullmatch(image, offset) is None:
            raise ValueError("invalid reference encoding")
        size = length // 4 * 3 - (2 if image.endswith("==") else int(image.endswith("=")))
        total += size
        if size <= 0 or size > MAX_REFERENCE_BYTES or total > MAX_REFERENCE_TOTAL_BYTES:
            raise ValueError("references exceed byte limit")
    return images


def _reference_image(upload: UploadFile, remaining_pixels: int) -> tuple[str, int]:
    raw = upload.file.read(MAX_REFERENCE_BYTES + 1)
    if not raw or len(raw) > MAX_REFERENCE_BYTES:
        raise ValueError("invalid reference size")
    with Image.open(io.BytesIO(raw)) as image:
        mime = _MIME_TYPES.get(image.format)
        if mime is None or upload.content_type not in (None, "", "application/octet-stream", mime):
            raise ValueError("unsupported or mismatched reference format")
        pixels = image.width * image.height
        if pixels > min(MAX_REFERENCE_PIXELS, remaining_pixels):
            raise ValueError("reference exceeds pixel limit")
        if getattr(image, "n_frames", 1) != 1:
            raise ValueError("animated references are not supported")
        image.verify()
    # Verify alone does not decode JPEG scan data or catch all truncated files.
    with Image.open(io.BytesIO(raw)) as image:
        image.load()
    return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii"), pixels


def _validated_request(form, request_type):
    fields, references, pixels = {}, [], 0
    allowed_fields = request_type.model_fields.keys() | _NOOP_FIELDS.keys()
    for name, value in form.multi_items():
        if isinstance(value, UploadFile):
            if name not in ("image", "image[]"):
                raise ValueError("unsupported upload field")
            try:
                reference, count = _reference_image(value, MAX_REFERENCE_TOTAL_PIXELS - pixels)
            except (OSError, SyntaxError, Image.DecompressionBombError):
                raise ValueError("invalid reference image") from None
            references.append(reference)
            pixels += count
        else:
            if name == "reference_images" or name not in allowed_fields or name in fields:
                raise ValueError("unsupported or duplicate edit field")
            if name in _NOOP_FIELDS and value != _NOOP_FIELDS[name]:
                raise ValueError("unsupported edit option")
            if name in _INTEGER_FIELDS:
                if not re.fullmatch(r"[+-]?[0-9]+", value.strip()):
                    raise ValueError("invalid integer field")
                value = int(value)
            elif name == "stream" and value == "false":
                value = False
            elif name == "upscale" and value in ("true", "false"):
                value = value == "true"
            fields[name] = value
    fields = {name: value for name, value in fields.items() if name not in _NOOP_FIELDS}
    return request_type.model_validate({**fields, "reference_images": tuple(references)})


async def read_edit_request(request, request_type):
    """Read only uploaded PNG/JPEG/WebP bytes, never remote image locations."""
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "multipart/form-data":
        raise HTTPException(400, {"code": "invalid_request", "message": "Image edits require multipart/form-data."})

    async def bounded_stream():
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_MULTIPART_BYTES:
                raise _TooLarge("multipart request exceeds byte limit")
            yield chunk

    parser = _EditMultipartParser(request.headers, bounded_stream(), max_files=MAX_REFERENCE_IMAGES,
                                  max_fields=len(request_type.model_fields) + len(_NOOP_FIELDS), max_part_size=128_000)
    try:
        length = request.headers.get("content-length", "")
        if length.isdigit() and int(length) > MAX_MULTIPART_BYTES:
            raise _TooLarge("multipart request exceeds byte limit")
        form = await parser.parse()
        if not parser.complete:
            raise MultiPartException("incomplete multipart request")
        return await anyio.to_thread.run_sync(_validated_request, form, request_type)
    except _TooLarge:
        raise HTTPException(413, {"code": "image_upload_too_large", "message": "Reference upload exceeds the size limit."}) from None
    except (MultiPartException, MultipartParseError, ValidationError, ValueError):
        # Do not echo filenames, prompt values, image bytes, or parser diagnostics.
        raise HTTPException(400, {"code": "invalid_request", "message": "Invalid image edit fields or reference images."}) from None
    except OSError:
        raise HTTPException(503, {"code": "upload_storage_unavailable", "message": "Reference upload storage is unavailable."}) from None
    finally:
        # Starlette closes these on MultiPartException only; also close on decode
        # errors, disconnects, cancellation, malformed parser data and success.
        for file in parser._files_to_close_on_error:
            file.close()
