"""Public Images input validation and safe client-facing error details."""
import re
from collections.abc import Collection
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BeforeValidator, StrictBool

BASE64_IMAGE_DATA = re.compile(r"[A-Za-z0-9+/]++={0,2}")


def _normalize_quality(value: object) -> object:
    if value == "standard":
        return "auto"
    if value == "max":
        return "high"
    return value


ImageQuality = Annotated[Literal["auto", "low", "medium", "high"], BeforeValidator(_normalize_quality)]


def _normalize_stream(value: object) -> object:
    # The original Literal[False] also accepted JSON 0 and 0.0.
    if type(value) in (int, float) and value == 0:
        return False
    return value


ImageStream = Annotated[StrictBool, BeforeValidator(_normalize_stream)]

# Even an unrecognized multipart/JSON field name can contain user data.
_IMAGE_OPTION_NAMES = {
    "background", "image", "image[]", "input_fidelity", "mask", "markup",
    "moderation", "output_compression", "partial_images", "reference_images", "style",
}


def safe_field_name(name: object, known_fields: Collection[str]) -> str | None:
    if isinstance(name, str) and (name in known_fields or name in _IMAGE_OPTION_NAMES):
        return name
    return None


class ImageOptionError(ValueError):
    """An invalid field combination with a fixed, public reason."""

    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field


def invalid_image_request(message: str, param: str | None = None) -> HTTPException:
    return HTTPException(400, {"code": "invalid_request", "param": param, "message": message})


def invalid_image_fields(errors, known_fields: Collection[str]) -> HTTPException:
    # Never forward validation inputs, library exceptions, or arbitrary field names.
    problems = {}
    for error in errors:
        location = error["loc"]
        if location[:1] == ("body",):
            location = location[1:]
        field = safe_field_name(location[0], known_fields) if location else None
        error_type = error["type"]
        cause = error.get("ctx", {}).get("error")
        if isinstance(cause, ImageOptionError):
            field, message = cause.field, str(cause)
        elif error_type == "json_invalid":
            message = "Invalid JSON body."
        elif error_type == "extra_forbidden":
            message = f"Unsupported field '{field}'." if field else "The request contains an unrecognized field."
        elif error_type == "missing" and field:
            message = f"Field '{field}' is required."
        elif field == "response_format":
            message = "Field 'response_format' only accepts 'b64_json'. Use that value or omit the field."
        elif field == "partial_images":
            message = "Only completed images are available. Omit 'partial_images' or set it to 0."
        elif field == "quality":
            message = "Field 'quality' accepts auto, low, medium, high, standard or max."
        elif field == "prompt":
            message = "Field 'prompt' must be nonblank text of at most 32000 characters."
        elif field == "size":
            message = "Field 'size' requires auto, a supported ratio, or WxH with dimensions from 64 to 4096."
        elif field:
            message = f"Invalid value for field '{field}'."
        else:
            message = "Invalid image request body."
        problems[message] = field
    param = next(iter(problems.values())) if len(problems) == 1 else None
    return invalid_image_request(" ".join(problems), param)
