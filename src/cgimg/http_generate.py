"""Reuse the existing account pool and vendored image engine for HTTP requests."""
from __future__ import annotations

import base64
import io
import logging

from PIL import Image

import cgimg._vendor_path  # noqa: F401
from cgimg.engine import account_wiring, image_thinking  # installs existing hooks
from cgimg.sizes import resolve_size
from services.protocol import conversation
from services.protocol.conversation import ConversationRequest, stream_image_outputs_with_pool

# The adapter reports only safe errors. Vendor diagnostics can contain account data.
logging.getLogger("chatgpt2api").disabled = True


def generate_images(payload, work=None) -> list[dict[str, str]]:
    request = ConversationRequest(model=payload.model, prompt=payload.prompt,
                                  size=resolve_size(payload.size), n=payload.n,
                                  quality=payload.quality, response_format="b64_json")
    data: list[dict[str, str]] = []
    image_thinking.set_thinking("auto")
    # This HTTP transport returns base64 only; do not create unused URL copies.
    # The HTTP dispatcher gives each job its own process for this temporary hook.
    save_image_bytes = conversation.save_image_bytes
    conversation.save_image_bytes = lambda *_args, **_kwargs: ""
    try:
        if work is not None:
            from cgimg.http_upstream import outputs
            stream = outputs(work, request)
        else:
            stream = stream_image_outputs_with_pool(request)
        for output in stream:
            if output.kind != "result":
                continue
            for item in output.data:
                encoded = item.get("b64_json")
                if not encoded:
                    continue
                raw = base64.b64decode(encoded, validate=True)
                with Image.open(io.BytesIO(raw)) as img:
                    if img.width * img.height > 20_000_000:
                        raise ValueError("image exceeds adapter pixel limit")
                    png = io.BytesIO()
                    img.save(png, format="PNG")
                data.append({"b64_json": base64.b64encode(png.getvalue()).decode("ascii")})
                if len(data) >= payload.n:
                    if work is not None:
                        from cgimg import http_managed
                        http_managed.generated(work)
                        stream.close()
                    return data
    except Exception:
        # Preserve already generated images if the account runs out mid-request.
        if not data:
            raise
    finally:
        conversation.save_image_bytes = save_image_bytes
        image_thinking.set_thinking("auto")
    return data
