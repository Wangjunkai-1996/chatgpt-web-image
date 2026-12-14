"""Reuse the existing account pool and vendored image engine for HTTP requests."""
from __future__ import annotations

from contextlib import nullcontext
import logging
from math import gcd
import sys
import time

import cgimg._vendor_path  # noqa: F401
from cgimg.engine import account_wiring, image_thinking  # installs existing hooks
from cgimg.engine.upstream_model import use_upstream_model
from cgimg.http_accounts import StoreUnavailable
from cgimg.http_image_output import InvalidImageOutput, checked_image
from cgimg.http_image_models import IMPLEMENTED_WEB_MODELS
from cgimg.http_image_trace import ImageResultError, no_image_reason, observe_conversation
from cgimg.http_leases import LeaseBusy
from cgimg.http_sqlite_ledger import LedgerUnavailable
from cgimg.http_sqlite_worker import SqliteTransportWork
from cgimg.http_web_gif import use_gif_results
from cgimg.http_web_edit import use_edit_uploads
from cgimg.http_upscale_slots import inference_slot
from cgimg import http_diagnostics as diag, super_resolution
from cgimg.sizes import has_web_aspect, resolve_size
from services.protocol import conversation
from services.protocol.conversation import ConversationRequest, stream_image_outputs_with_pool

# The adapter reports only safe errors. Vendor diagnostics can contain account data.
logging.getLogger("chatgpt2api").disabled = True


def generate_images(payload, work=None, *, trace=None) -> list[dict[str, str]]:
    trace = work if work is not None else trace
    diag.enter(trace, "process")
    if payload.model not in IMPLEMENTED_WEB_MODELS:
        raise ValueError("unsupported web image model")
    if payload.explicit_upscale:
        try:
            with inference_slot(trace):
                try:
                    super_resolution.ensure_upscale_ready()
                finally:
                    super_resolution.release_upscale_session()
        except super_resolution.SuperResolutionError as exc:
            diag.capture(trace, exc, code="upscale_failed")
            raise
    # Keep the vendor's picture route; the requested model is sent unchanged on
    # both web requests by the existing driver override. Legacy Image 2 keeps its
    # configured driver. Each HTTP job owns its process and restores these hooks.
    model = None if payload.model == "gpt-image-2" else payload.model
    references = getattr(payload, "reference_images", ())
    # Edit filtering must wrap the active record parser, including the GIF parser.
    with (use_upstream_model(model),
          (use_gif_results() if payload.output_format == "gif" else nullcontext()),
          (use_edit_uploads(deadline=getattr(work, "deadline", None)) if references else nullcontext()),
          observe_conversation(conversation, trace)):
        return _generate_images(payload, work, trace)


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


def _generate_images(payload, work, trace):
    sqlite = isinstance(work, SqliteTransportWork)
    size = resolve_size(payload.size)
    target_size = payload.target_size
    upscale = payload.allow_ai_upscale
    prompt = _web_prompt(payload)
    if target_size is not None and not has_web_aspect(*target_size):
        width, height = target_size
        divisor = gcd(width, height)
        prompt += f"\n\nUse a {width // divisor}:{height // divisor} aspect ratio for the image canvas."
        size = None
    request = ConversationRequest(model="gpt-image-2", prompt=prompt,
                                  images=list(getattr(payload, "reference_images", ())),
                                  size=size, n=payload.n,
                                  quality=payload.quality, response_format="b64_json")
    data: list[dict[str, str]] = []
    image_thinking.set_thinking("auto")
    # Scope Base64 result formatting to this one-image worker process.
    format_image_result = conversation.format_image_result

    def format_http_result(items, prompt, response_format, base_url=None, created=None, message=""):
        if response_format != "b64_json":
            return format_image_result(items, prompt, response_format, base_url, created, message)
        started = time.monotonic()
        images = []
        for item in items:
            encoded = str(item.get("b64_json") or "").strip()
            if encoded:
                revised_prompt = str(item.get("revised_prompt") or prompt).strip() or prompt
                images.append({"b64_json": encoded, "url": "", "revised_prompt": revised_prompt})
        result = {"created": created or int(time.time()), "data": images}
        if message and not images:
            result["message"] = message
        diag.timing(trace, "formatter", time.monotonic() - started)
        return result

    conversation.format_image_result = format_http_result
    stream = None
    saw_message = saw_result = False
    reply = None
    try:
        if work is not None:
            from cgimg import http_managed
            from cgimg.http_upstream import outputs
            generated = work.generated if sqlite else lambda: http_managed.generated(work)
            # The vendor request carries only the transport format (b64_json).
            work.image_format = payload.output_format
            stream = outputs(work, request)
        else:
            stream = stream_image_outputs_with_pool(request)
        for output in stream:
            if output.kind == "message":
                saw_message = True
                reply = output.text
            if output.kind != "result":
                continue
            saw_result = True
            streamed_id = getattr(work, "stream_conversation_id", None)
            correlated = bool(streamed_id and streamed_id == getattr(output, "conversation_id", None))
            if sqlite and not correlated:
                raise ImageResultError("image_result_missing")

            def record_source():
                if evidence := getattr(work, "upstream_evidence", None):
                    evidence["source_validated"] = True
                    evidence["source_correlated"] = correlated
                if correlated:
                    generated()

            for item in output.data:
                encoded = item.get("b64_json")
                if not encoded:
                    continue
                diag.enter(trace, "process")
                result_item = {}
                try:
                    result_item["b64_json"] = checked_image(
                        encoded, payload.output_format, convert_static=True, target_size=target_size, upscale=upscale,
                        frame_count=payload.frame_count, frame_duration_ms=payload.frame_duration_ms,
                        trace=trace, on_validated=record_source if work is not None else None,
                        output_metadata=result_item if payload.stream else None,
                    )
                except super_resolution.SuperResolutionError as exc:
                    diag.capture(trace, exc, code="upscale_failed")
                    raise
                except LeaseBusy as exc:
                    diag.capture(trace, exc, code="lease_revoked")
                    raise
                except (StoreUnavailable, LedgerUnavailable):
                    raise
                except Exception as exc:
                    # PIL also uses OSError without an errno for malformed data.
                    invalid = (isinstance(exc, (ValueError, SyntaxError, EOFError))
                               or isinstance(exc, OSError) and exc.errno is None)
                    code = "invalid_image" if invalid else "local_processing_error"
                    diag.capture(trace, exc, code=code)
                    raise InvalidImageOutput("invalid upstream image output") from None
                data.append(result_item)
                if len(data) >= payload.n:
                    if work is not None and not correlated:
                        generated()
                    return data
    except (InvalidImageOutput, super_resolution.SuperResolutionError):
        raise
    except Exception as exc:
        # Legacy batches keep completed images; managed accounting must succeed.
        if not data or work is not None:
            if work is None:
                diag.capture(trace, exc)
            raise
    finally:
        conversation.format_image_result = format_image_result
        image_thinking.set_thinking("auto")
        if stream is not None and hasattr(stream, "close"):
            pending_error = sys.exception()
            try:
                stream.close()
            except Exception:
                if not data and pending_error is None:
                    raise
                # Cleanup must preserve validated output and the original failure.
                logging.getLogger(__name__).warning("image_stream_cleanup_failed")
    if not data:
        reason = no_image_reason(trace, saw_message=saw_message, saw_result=saw_result, reply=reply)
        stage = "stream" if reason in {"local_file_required", "text_only_response"} else None
        diag.capture(trace, None, stage=stage, code="no_image", terminal_reason=reason)
    return data
