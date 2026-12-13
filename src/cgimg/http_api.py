"""Private OpenAI Images gateway with isolated concurrent image workers."""
from __future__ import annotations

import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal, Self

import anyio.to_thread
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from cgimg.http_accounts import read_dispatch_pool
from cgimg.http_capacity import (AuthenticationUnavailable, NoAccountsConfigured,
                                 RequestDeadlineExceeded, eligible_account_count)
from cgimg.http_dispatch import CapacityError, Dispatcher
from cgimg.http_edits import MAX_REFERENCE_IMAGES, read_edit_request, validate_reference_sources
from cgimg.http_event_log import image_event_log
from cgimg.http_error_archive import ImageCase, bind_case
from cgimg import http_diagnostics as diag, http_dispatch, http_management_api
from cgimg.http_maintenance import Maintenance
from cgimg.http_image_models import ImageModel, IMPLEMENTED_WEB_MODELS, MAX_GIF_FRAMES, MAX_GIF_PIXELS
from cgimg.http_image_stream import completed_image_response
from cgimg.http_image_trace import ImageResultError, REQUEST_ID_HEADER, RESULT_ERROR_CODES, request_id
from cgimg.http_image_validation import ImageOptionError, ImageQuality, ImageStream, invalid_image_fields, safe_field_name
from cgimg.sizes import resolve_size
from cgimg.super_resolution import SuperResolutionError

_IMAGE_FAILURE = "Image generation failed before an image was returned. The upstream result is unknown."
_IMAGE_ROUTES = {"/v1/images/generations": "generate", "/v1/images/edits": "edit"}
_IMAGE_RESULT_MESSAGES = {
    "content_policy_violation": "The image request was blocked by upstream content policy.",
    "local_file_required": "The upstream needs a local file or project to fulfill the prompt. "
    "Describe the image directly, upload a reference image through /v1/images/edits, "
    "or run the local project and save its output on your device.",
    "text_only_response": "The upstream replied with text and returned no image. "
    "Describe the desired image directly and include any required visual references.",
    "image_result_missing": "The upstream signaled an image result or tool activity, "
    "but no image was available to return.",
    "image_upstream_turn_error": "The upstream ended the image request with an error and returned no image.",
    "result_poll_timeout": "The upstream did not return an image before result polling timed out. "
    "The generation outcome is unknown.",
    "upstream_quota_exhausted": "The upstream account reported insufficient image generation quota. "
    "No image was returned.",
}

class ImageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    _sub2api_request_id: str | None = PrivateAttr(default=None)
    _deadline: float | None = PrivateAttr(default=None)
    model: ImageModel = "gpt-image-2"
    prompt: str = Field(min_length=1, max_length=32000)
    n: int = Field(default=1, ge=1, le=4, strict=True)
    size: str = "1:1"
    quality: ImageQuality = "auto"
    response_format: Literal["b64_json"] = "b64_json"
    stream: ImageStream = False
    partial_images: int = Field(default=0, ge=0, le=0, strict=True, exclude=True)
    output_format: Literal["png", "jpeg", "webp", "gif"] = "png"
    upscale: bool | None = Field(default=None, strict=True, description=(
        "For static images, automatically use AI upscaling only for an explicit WxH above "
        "4,194,304 pixels when enlargement is needed; smaller targets use ordinary resizing. "
        "Pass false to disable AI upscaling, or true to enable it at any size and double the "
        "native image without a WxH."
    ))
    frame_count: int | None = Field(default=None, ge=2, le=MAX_GIF_FRAMES, strict=True)
    frame_duration_ms: int | None = Field(default=None, ge=10, le=655350, multiple_of=10, strict=True)
    user: str | None = Field(default=None, max_length=256)

    @property
    def explicit_upscale(self) -> bool:
        return self.upscale is True

    @property
    def target_size(self) -> tuple[int, int] | None:
        if self.output_format == "gif" or "x" not in self.size.lower():
            return None
        width, height = map(int, resolve_size(self.size).split("x"))
        return width, height

    @property
    def allow_ai_upscale(self) -> bool:
        if self.upscale is not None:
            return self.upscale
        target = self.target_size
        return target is not None and target[0] * target[1] > 2048 * 2048

    @model_validator(mode="after")
    def valid_animation(self) -> Self:
        if self.output_format == "gif":
            if self.upscale:
                raise ImageOptionError("upscale", "Field 'upscale' requires static image output.")
            if self.model not in ("gpt-image-2.6-flare", "gpt-image-2.6-sunburst"):
                raise ImageOptionError("output_format", "GIF output_format requires a GPT Image 2.6 model.")
            width, height = map(int, resolve_size(self.size).split("x"))
            if self.frame_count is not None and width * height * self.frame_count > MAX_GIF_PIXELS:
                raise ImageOptionError("frame_count", "Reduce frame_count or size to fit the animation pixel limit.")
        elif self.frame_count is not None or self.frame_duration_ms is not None:
            field = "frame_count" if self.frame_count is not None else "frame_duration_ms"
            raise ImageOptionError(field, f"Field '{field}' requires GIF output.")
        return self

    @field_validator("prompt")
    @classmethod
    def nonempty_prompt(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("prompt must not be blank")
        return value

    @field_validator("size")
    @classmethod
    def valid_size(cls, value: str) -> str:
        if value == "auto":
            return "1:1"
        width, height = map(int, resolve_size(value).split("x"))
        if min(width, height) < 64 or max(width, height) > 4096:
            raise ValueError("size dimensions must be between 64 and 4096")
        return value


class ImageEditRequest(ImageRequest):
    reference_images: tuple[str, ...] = Field(min_length=1, max_length=MAX_REFERENCE_IMAGES)

    _valid_references = field_validator("reference_images")(validate_reference_sources)


def failure(status: int, code: str, message: str, **headers: str) -> HTTPException:
    return HTTPException(status, {"code": code, "message": message}, headers)


def _request_timeout() -> HTTPException:
    return failure(504, "image_request_timeout", "The image request deadline was exceeded.")


def create_app(api_key: str, max_concurrency: int = 4, *, management=None, batch_concurrency: int = 4,
               admission_wait_secs: int = 0, batch_two_canary_percent: int = 0) -> FastAPI:
    if len(api_key) < 24:
        raise RuntimeError("CGIMG_API_KEY_FILE must contain a key of at least 24 characters")
    dispatcher = Dispatcher(max_concurrency=max_concurrency, batch_concurrency=batch_concurrency,
                            admission_wait_secs=admission_wait_secs, batch_two_canary_percent=batch_two_canary_percent)
    maintenance = Maintenance() if management else None

    @asynccontextmanager
    async def lifespan(app):
        limiter = anyio.to_thread.current_default_thread_limiter()
        previous_tokens = limiter.total_tokens
        # Blocking generation requests must not exhaust the framework's default 40.
        limiter.total_tokens = max_concurrency + dispatcher.admission_waiters + 8
        with image_event_log(os.environ.get("CGIMG_IMAGE_EVENT_LOG_DIR")):
            if maintenance:
                maintenance.start()
            try:
                yield
            finally:
                if maintenance:
                    maintenance.close()
                dispatcher.close()
                limiter.total_tokens = previous_tokens

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.generate = dispatcher.generate
    app.state.accounts = read_dispatch_pool
    edit_uploads = anyio.CapacityLimiter(1)

    async def authenticate(request: Request):
        actual = request.headers.get("authorization", "").encode()
        expected = ("Bearer " + api_key).encode()
        if not secrets.compare_digest(actual, expected):
            raise failure(401, "invalid_api_key", "Invalid API key.",
                          **{"WWW-Authenticate": "Bearer"})
        if route := _IMAGE_ROUTES.get(request.url.path):
            started = request.state.image_started_at = time.monotonic()
            request.state.image_deadline = started + int(os.environ.get("CGIMG_TASK_TIMEOUT", "900"))
            request.state.image_route = route
            request.state.image_request_id = request_id(request.headers.get(REQUEST_ID_HEADER))
            request.state.image_case = ImageCase()
            with bind_case(request.state.image_case):
                yield
        else:
            yield

    def image_response(request: Request, response: Response, *, images: int = 0,
                       error_code: str | None = None, param: str | None = None) -> Response:
        state = request.state
        if hasattr(state, "image_started_at"):
            transport = "sse" if response.media_type == "text/event-stream" else "json"
            diag.image_request_result(state.image_route, getattr(state, "image_requested", None),
                                      images, response.status_code, transport, error_code,
                                      time.monotonic() - state.image_started_at, state.image_request_id,
                                      stage=getattr(state, "image_stage", "validate"), param=param)
        return response

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        detail = exc.detail if isinstance(exc.detail, dict) else {
            "code": "http_error", "message": str(exc.detail)}
        kind = "server_error" if exc.status_code >= 500 else "invalid_request_error"
        response = JSONResponse({"error": {"param": None, **detail, "type": kind}},
                                status_code=exc.status_code, headers=exc.headers)
        # Dependency cleanup can run before the exception handler prepares the response.
        with bind_case(getattr(request.state, "image_case", None)):
            return image_response(request, response, error_code=detail.get("code", "http_error"),
                                  param=safe_field_name(detail.get("param"), ImageRequest.model_fields))

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        return await http_error(request, invalid_image_fields(exc.errors(), ImageRequest.model_fields))

    @app.get("/healthz")
    async def health():
        return {"status": "ok"}

    @app.get("/readyz", dependencies=[Depends(authenticate)])
    def ready():
        accounts = app.state.accounts()
        if app.state.accounts is read_dispatch_pool:
            configured, count = accounts.configured, eligible_account_count(accounts)
        else:
            configured = count = len(accounts)
        if not configured:
            raise failure(503, "upstream_not_configured", "Import a ChatGPT account first.")
        return {"status": "configured", "accounts": count,
                "max_concurrency": max_concurrency, **dispatcher.activity(),
                "batch_concurrency": dispatcher.batch_concurrency,
                "batch_two_canary_percent": dispatcher.batch_two_canary_percent,
                "admission_wait_secs": dispatcher.admission_wait_secs,
                "note": "Local account presence only; upstream quota is not probed."}

    @app.get("/v1/models", dependencies=[Depends(authenticate)])
    async def models():
        return {"object": "list", "data": [{"id": model, "object": "model",
                "created": 0, "owned_by": "chatgpt-web-image"} for model in IMPLEMENTED_WEB_MODELS]}

    @app.post("/v1/images/generations", dependencies=[Depends(authenticate)])
    def generate(payload: ImageRequest, request: Request):
        request.state.image_case.model = payload.model
        payload._sub2api_request_id = request.state.image_request_id
        payload._deadline = request.state.image_deadline
        request.state.image_requested = payload.n
        request.state.image_stage = "dispatch"
        response = None
        try:
            if app.state.accounts is not read_dispatch_pool and not app.state.accounts():
                raise NoAccountsConfigured()
            data = app.state.generate(payload)[:payload.n]
            request.state.image_stage = "response"
            if payload.stream and data:
                event = "image_edit.completed" if isinstance(payload, ImageEditRequest) else "image_generation.completed"
                response = completed_image_response(data, event, payload.output_format)
        except NoAccountsConfigured:
            raise failure(503, "upstream_not_configured", "Import a ChatGPT account first.") from None
        except CapacityError as exc:
            exc.log_rejection(payload._sub2api_request_id)
            raise failure(429, "server_busy", "Image workers or eligible accounts are busy.",
                          **{"Retry-After": "10"}) from None
        except AuthenticationUnavailable:
            raise failure(502, "image_auth_unavailable",
                          "Upstream account authentication failed before image generation was submitted. "
                          "No usable replacement account completed the request.") from None
        except RequestDeadlineExceeded:
            raise _request_timeout() from None
        except SuperResolutionError:
            raise failure(503, "upscale_failed", "Local AI upscaling failed. Check the gateway model and runtime.") from None
        except ImageResultError as exc:
            detail = {"code": RESULT_ERROR_CODES[exc.reason], "message": _IMAGE_RESULT_MESSAGES[exc.reason]}
            if exc.reason == "content_policy_violation":
                raise HTTPException(400, detail) from None
            if exc.reason == "local_file_required":
                raise HTTPException(422, {**detail, "param": "prompt"}) from None
            raise HTTPException(502, detail) from None
        except Exception:
            # Upstream exceptions can contain tokens, account names or prompts.
            raise failure(502, "image_generation_failed", _IMAGE_FAILURE) from None
        if not data:
            raise failure(502, "image_generation_failed", _IMAGE_FAILURE)
        if response is None:
            # Encode image base64 in this worker thread, keeping the event loop free.
            response = JSONResponse({"created": int(time.time()), "data": data})
        return image_response(request, response, images=len(data))

    @app.post("/v1/images/edits", dependencies=[Depends(authenticate)])
    async def edit(request: Request):
        try:
            edit_uploads.acquire_nowait()
        except anyio.WouldBlock:
            CapacityError("Reference upload validation is busy.", reason="edit_upload_busy",
                          max_workers=max_concurrency).log_rejection(request.headers.get(REQUEST_ID_HEADER))
            raise failure(429, "server_busy", "Reference upload validation is busy.",
                          **{"Retry-After": "10"}) from None
        started = time.monotonic()
        request.state.image_stage = "edit_upload"
        reference_count = 0
        try:
            deadline = request.state.image_deadline
            remaining = deadline - started
            if remaining <= 0:
                raise _request_timeout()
            with anyio.move_on_after(remaining) as upload_scope:
                payload = await read_edit_request(request, ImageEditRequest)
            if upload_scope.cancel_called or time.monotonic() >= deadline:
                raise _request_timeout()
            reference_count = len(payload.reference_images)
        finally:
            edit_uploads.release()
            diag.edit_upload_timing(request.headers.get(REQUEST_ID_HEADER), started, reference_count,
                                    getattr(request.state, "image_upload_bytes", 0))
        return await anyio.to_thread.run_sync(generate, payload, request)

    if management:
        http_management_api.mount(app, management, api_key, http_dispatch.cancel_managed)
    return app


def application() -> FastAPI:
    """Uvicorn factory; keep the gateway key outside the image and environment."""
    key_path = os.environ.get("CGIMG_API_KEY_FILE", "/run/secrets/cgimg_api_key")
    return create_app(Path(key_path).read_text(encoding="utf-8").strip(),
                      max_concurrency=int(os.environ.get("CGIMG_MAX_CONCURRENCY", "4")),
                      batch_concurrency=int(os.environ.get("CGIMG_BATCH_CONCURRENCY", "1")),
                      batch_two_canary_percent=int(os.environ.get("CGIMG_BATCH_TWO_CANARY_PERCENT", "0")),
                      admission_wait_secs=int(os.environ.get("CGIMG_ADMISSION_WAIT_SECS", "0")),
                      management=http_management_api.Settings.from_env())
