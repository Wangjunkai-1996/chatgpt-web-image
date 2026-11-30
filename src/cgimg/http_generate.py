"""Reuse the existing account pool and vendored image engine for HTTP requests."""
from __future__ import annotations

from contextlib import nullcontext
import logging

import cgimg._vendor_path  # noqa: F401
from cgimg.engine import account_wiring, image_thinking  # installs existing hooks
from cgimg.engine.upstream_model import use_upstream_model
from cgimg.http_image_output import InvalidImageOutput, checked_image
from cgimg.http_image_models import IMPLEMENTED_WEB_MODELS
from cgimg.http_web_gif import use_gif_results
from cgimg.http_web_edit import use_edit_uploads
from cgimg import http_diagnostics as diag, super_resolution
from cgimg.sizes import resolve_size
from services.protocol import conversation
from services.protocol.conversation import ConversationRequest, stream_image_outputs_with_pool

# The adapter reports only safe errors. Vendor diagnostics can contain account data.
logging.getLogger("chatgpt2api").disabled = True


def generate_images(payload, work=None) -> list[dict[str, str]]:
    diag.enter(work, "process")
    if payload.model not in IMPLEMENTED_WEB_MODELS:
        raise ValueError("unsupported web image model")
    if payload.upscale:
        try:
            super_resolution.ensure_upscale_ready()
        except super_resolution.SuperResolutionError as exc:
            diag.capture(work, exc, code="upscale_failed")
            raise
    # Keep the vendor's picture route; the requested model is sent unchanged on
    # both web requests by the existing driver override. Legacy Image 2 keeps its
    # configured driver. Each HTTP job owns its process and restores these hooks.
    model = None if payload.model == "gpt-image-2" else payload.model
    references = getattr(payload, "reference_images", ())
    with (use_upstream_model(model), (use_edit_uploads() if references else nullcontext()),
          (use_gif_results() if payload.output_format == "gif" else nullcontext())):
        return _generate_images(payload, work)


def _web_prompt(payload):
    if payload.output_format != "gif":
        return payload.prompt
    hints = ["Generate an animated GIF directly with the image generation tool.",
             "Return the original animated GIF. Do not use Python, code, or a static sprite sheet as the result."]
    if payload.frame_count is not None:
        hints.append(f"Set the image tool's animation.frame_count to exactly {payload.frame_count}; use a grid with enough cells.")
    if payload.frame_duration_ms is not None:
        hints.append(f"Set the image tool's animation.frame_duration_ms to exactly {payload.frame_duration_ms}.")
    return payload.prompt + "\n\n" + " ".join(hints)


def _generate_images(payload, work=None):
    size = resolve_size(payload.size)
    target_size = None
    if payload.output_format != "gif" and "x" in payload.size.lower():
        width, height = map(int, size.split("x"))
        target_size = (width, height)
    upscale = target_size is not None if payload.upscale is None else payload.upscale
    request = ConversationRequest(model="gpt-image-2", prompt=_web_prompt(payload),
                                  images=list(getattr(payload, "reference_images", ())),
                                  size=size, n=payload.n,
                                  quality=payload.quality, response_format="b64_json")
    data: list[dict[str, str]] = []
    image_thinking.set_thinking("auto")
    # This HTTP transport returns base64 only; do not create unused URL copies.
    # The HTTP dispatcher gives each job its own process for this temporary hook.
    save_image_bytes = conversation.save_image_bytes
    conversation.save_image_bytes = lambda *_args, **_kwargs: ""
    stream = None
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
                diag.enter(work, "process")
                try:
                    checked = checked_image(encoded, payload.output_format, convert_static=True,
                                            target_size=target_size, upscale=upscale,
                                            frame_count=payload.frame_count,
                                            frame_duration_ms=payload.frame_duration_ms)
                except super_resolution.SuperResolutionError as exc:
                    diag.capture(work, exc, code="upscale_failed")
                    raise
                except Exception as exc:
                    # PIL also uses OSError without an errno for malformed data.
                    invalid = (isinstance(exc, (ValueError, SyntaxError, EOFError))
                               or isinstance(exc, OSError) and exc.errno is None)
                    code = "invalid_image" if invalid else "local_processing_error"
                    diag.capture(work, exc, code=code)
                    raise InvalidImageOutput("invalid upstream image output") from None
                data.append({"b64_json": checked})
                if len(data) >= payload.n:
                    if work is not None:
                        from cgimg import http_managed
                        http_managed.generated(work)
                    return data
    except (InvalidImageOutput, super_resolution.SuperResolutionError):
        raise
    except Exception:
        # Preserve already generated images if the account runs out mid-request.
        if not data:
            raise
    finally:
        conversation.save_image_bytes = save_image_bytes
        image_thinking.set_thinking("auto")
        if stream is not None and hasattr(stream, "close"):
            stream.close()
    return data
