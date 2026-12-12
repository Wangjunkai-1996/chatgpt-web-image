"""Select original ChatGPT GIF assets without returning their sprite previews."""
from __future__ import annotations

from contextlib import contextmanager
import re

import cgimg._vendor_path  # noqa: F401
from cgimg import http_image_output
from services.openai_backend_api import OpenAIBackendAPI
from services.protocol import conversation
from utils.helper import ensure_ok

_POINTER = re.compile(r"(file-service|sediment)://([A-Za-z0-9_-]+)")


def _object(value):
    return value if isinstance(value, dict) else {}


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _gif_assets(message):
    message = _object(message)
    if _object(message.get("author")).get("role") not in {"tool", "assistant"}:
        return
    content = _object(message.get("content"))
    parts = content.get("parts")
    if content.get("content_type") != "multimodal_text" or not isinstance(parts, list):
        return
    for part in parts:
        part = _object(part)
        if part.get("content_type") != "image_asset_pointer":
            continue
        nested = part.get("image_asset_pointer")
        asset = nested if isinstance(nested, dict) else part
        if asset.get("mime_type") == "image/gif":
            yield part, asset


def gif_asset_ids(message):
    """Read complete GIF originals using ChatGPT frontend module ccwJ's shape.

    The 2026-11-29 frontend separates asset_pointer (original GIF) from
    metadata.generation.spritesheet (preview) and gif_speed_variants. Only the
    original is returned; those nested pointers must never enter the ID pool.
    """
    message = _object(message)
    file_ids, sediment_ids = [], []
    if message.get("status") not in (None, "finished_successfully"):
        return file_ids, sediment_ids
    for part, asset in _gif_assets(message):
        generation = _object(_object(asset.get("metadata")).get("generation"))
        height, generated_height = asset.get("height"), generation.get("height")
        paragen = _object(message.get("metadata")).get("image_gen_paragen_metadata")
        if _number(height) and (generated_height < height if _number(generated_height)
                                else isinstance(paragen, dict)):
            continue
        pointer = part.get("asset_pointer")
        if not isinstance(pointer, str) or not pointer.strip():
            pointer = asset.get("asset_pointer")
        match = _POINTER.fullmatch(pointer.strip()) if isinstance(pointer, str) else None
        if match:
            target = file_ids if match[1] == "file-service" else sediment_ids
            if match[2] not in target:
                target.append(match[2])
    return file_ids, sediment_ids


def _event_message(event):
    event = _object(event)
    value = _object(event.get("v"))
    return event.get("message") or value.get("message") or value


def _gif_records(_backend, data):
    records = []
    data = _object(data)
    mapping = _object(data.get("mapping"))
    messages = [(key, _object(node).get("message")) for key, node in mapping.items()]
    if isinstance(data.get("messages"), list):
        messages.extend((str(index), item) for index, item in enumerate(data["messages"]))
    for message_id, message in messages:
        message = _object(message)
        file_ids, sediment_ids = gif_asset_ids(message)
        if file_ids or sediment_ids:
            records.append({"message_id": message.get("id") or message_id,
                            "create_time": message.get("create_time") or 0,
                            "file_ids": file_ids, "sediment_ids": sediment_ids})
    return records


def download_bounded_images(backend, urls):
    images = []
    for url in urls:
        # Reuse the existing session so managed auth, redirects and guards apply.
        response = backend.session.get(url, timeout=120, stream=True)
        try:
            ensure_ok(response, "image_download")
            length = response.headers.get("Content-Length", "")
            if str(length).isdigit() and int(length) > http_image_output.MAX_IMAGE_BYTES:
                raise http_image_output.InvalidImageOutput("image exceeds adapter encoded size limit")
            raw = bytearray()
            for chunk in response.iter_content():
                if len(raw) + len(chunk) > http_image_output.MAX_IMAGE_BYTES:
                    raise http_image_output.InvalidImageOutput("image exceeds adapter encoded size limit")
                raw.extend(chunk)
            image = bytes(raw)
            if image not in images:
                images.append(image)
        finally:
            response.close()
    return images


@contextmanager
def use_gif_results():
    """Limit one HTTP worker's entire generation stream to original GIF assets.

    ponytail: hooks are process-wide, matching one job per HTTP worker process.
    Incomplete SSE patches wait for the existing full-conversation poll instead
    of guessing an artifact's MIME type or accepting a sprite preview.
    """
    original_update = conversation.update_conversation_state
    original_records = OpenAIBackendAPI._extract_image_tool_records
    original_download = OpenAIBackendAPI.download_image_bytes

    def update(state, payload, event=None):
        file_ids, sediment_ids = list(state.file_ids), list(state.sediment_ids)
        original_update(state, payload, event)
        state.file_ids[:], state.sediment_ids[:] = file_ids, sediment_ids
        message = _event_message(event)
        # The context is GIF-only: even an untyped patch must reach final polling.
        state.turn_use_case = "image gen"
        files, sediments = gif_asset_ids(message)
        conversation.add_unique(state.file_ids, files)
        conversation.add_unique(state.sediment_ids, sediments)

    conversation.update_conversation_state = update
    OpenAIBackendAPI._extract_image_tool_records = _gif_records
    OpenAIBackendAPI.download_image_bytes = download_bounded_images
    try:
        yield
    finally:
        conversation.update_conversation_state = original_update
        OpenAIBackendAPI._extract_image_tool_records = original_records
        OpenAIBackendAPI.download_image_bytes = original_download
