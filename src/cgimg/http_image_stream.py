"""Serialize completed Images results after generation succeeds."""
import json
import re
import time
from collections import deque
from collections.abc import Iterator

from fastapi.responses import StreamingResponse

from cgimg.http_image_summary import ImageSummary
from cgimg.http_image_validation import BASE64_IMAGE_DATA

_CHUNK_SIZE = 256 * 1024
_PIXEL_SIZE = re.compile(r"[1-9][0-9]*x[1-9][0-9]*")


def completed_image_response(images: list[dict], event: str, output_format: str, *,
                             summary: ImageSummary | None = None) -> StreamingResponse:
    # Starlette sends the status before iterating. Validate the whole batch here.
    for image in images:
        if not isinstance(image, dict):
            raise ValueError("Invalid image result")
        encoded = image.get("b64_json")
        size = image.get("size")
        if (not isinstance(encoded, str) or len(encoded) % 4 or not BASE64_IMAGE_DATA.fullmatch(encoded)
                or not isinstance(size, str) or not _PIXEL_SIZE.fullmatch(size)
                or image.get("output_format") != output_format):
            raise ValueError("Incomplete image result")
    batch_event = None
    if summary is not None:
        payload = json.dumps({"type": "image_batch.completed", "summary": summary}, separators=(",", ":"))
        batch_event = f"event: image_batch.completed\ndata: {payload}\n\n".encode("ascii")
    return StreamingResponse(_completed_events(deque(images), event, int(time.time()), batch_event),
                             media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


def _completed_events(images: deque[dict], event: str, created: int, batch_event: bytes | None) -> Iterator[bytes]:
    while images:
        image = images.popleft()
        metadata = {"type": event, "created_at": created,
                    "size": image["size"], "output_format": image["output_format"]}
        prefix = json.dumps(metadata, separators=(",", ":"))[:-1]
        yield f'event: {event}\ndata: {prefix},"b64_json":"'.encode("ascii")
        # The checked Base64 alphabet is JSON-safe. Keep each transport write bounded.
        for offset in range(0, len(image["b64_json"]), _CHUNK_SIZE):
            yield image["b64_json"][offset:offset + _CHUNK_SIZE].encode("ascii")
        del image
        yield b'"}\n\n'
    if batch_event is not None:
        yield batch_event
    yield b"data: [DONE]\n\n"
