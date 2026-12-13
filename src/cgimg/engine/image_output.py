"""Validate generated images before saving them in the user's output directory."""
import base64
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from io import BytesIO
from pathlib import Path

from PIL import Image

import cgimg._vendor_path  # noqa: F401
from services.protocol import conversation

_IEND = b"\0\0\0\0IEND\xaeB\x60\x82"
_local = ContextVar("local_image_output", default=False)
_format = conversation.format_image_result


class LocalImageError(RuntimeError):
    """The returned image could not be decoded or saved locally."""


def _format_result(items, prompt, response_format, base_url=None, created=None, message=""):
    # The vendor normally writes even Base64 results to a second, unchecked cache.
    # Our serial local stream only consumes data. Leave unrelated calls alone.
    if _local.get() and response_format == "b64_json":
        return {"data": [item for item in items if str(item.get("b64_json") or "").strip()]}
    return _format(items, prompt, response_format, base_url, created, message)


conversation.format_image_result = _format_result


@contextmanager
def local_image_results():
    token = _local.set(True)
    try:
        yield
    finally:
        _local.reset(token)


def _png_bytes(encoded: str) -> bytes:
    raw = base64.b64decode(encoded, validate=True)
    with BytesIO(raw) as stream, Image.open(stream) as image:
        if image.format != "PNG":
            with BytesIO() as png:
                if image.mode == "CMYK":
                    image = image.convert("RGB")
                image.save(png, format="PNG")
                return png.getvalue()
        image.verify()
        # Pillow stops at the first IEND header without validating its CRC.
        if not raw.endswith(_IEND) or stream.tell() < len(raw) - 4:
            raise ValueError("Invalid PNG end chunk")
    with Image.open(BytesIO(raw)) as image:
        image.load()
    return raw


def save_png(encoded: str, path: str) -> None:
    try:
        data = _png_bytes(encoded)
        output = Path(path).open("xb")
        try:
            with output:
                if output.write(data) != len(data):
                    raise OSError("Incomplete image write")
        except BaseException:
            with suppress(OSError):
                Path(path).unlink(missing_ok=True)
            raise
    except Exception as exc:
        raise LocalImageError(f"Could not decode or save the generated image at {path}") from exc
