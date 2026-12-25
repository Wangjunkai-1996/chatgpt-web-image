"""Private OpenAI Images gateway with isolated concurrent image workers."""
from __future__ import annotations

import logging
import os
import secrets
import time
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Literal, Self

import anyio.to_thread
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from cgimg.http_account_backend import JSON, SQLITE, SQLITE_READONLY, configured_backend
from cgimg.http_accounts import StoreUnavailable, read_dispatch_pool
from cgimg.http_capacity import (AuthenticationUnavailable, NoAccountsConfigured,
                                 RequestDeadlineExceeded, eligible_account_count)
from cgimg.http_dispatch import CapacityError, Dispatcher, DispatchOutcome
from cgimg.http_edits import MAX_REFERENCE_IMAGES, read_edit_request, validate_reference_sources
from cgimg.http_event_log import image_event_log
from cgimg.http_error_archive import ImageCase, bind_case
from cgimg import http_diagnostics as diag, http_dispatch, http_management_api, http_sqlite_admin, http_sqlite_readonly
from cgimg.http_maintenance import Maintenance
from cgimg.http_image_models import ImageModel, IMPLEMENTED_WEB_MODELS, MAX_GIF_FRAMES, MAX_GIF_PIXELS
from cgimg.http_image_stream import completed_image_response
from cgimg.http_image_summary import completed_summary, failed_summary
from cgimg.http_image_trace import ImageResultError, REQUEST_ID_HEADER, request_id
from cgimg.http_image_validation import ImageOptionError, ImageQuality, ImageStream, invalid_image_fields, safe_field_name
from cgimg.http_operations import monitoring
from cgimg.http_protocol_stats import IMAGE_ROUTES, MODELS_PATH, ProtocolStats
from cgimg.http_release_control import ReleaseControl, service_gate
from cgimg.http_result_errors import GENERATION_FAILED, RESULT_ERRORS, ResultErrorSpec
from cgimg.http_sqlite_candidates import dispatch_readiness
from cgimg.http_sqlite_ledger import LedgerUnavailable, SqliteLedger
from cgimg.http_sqlite_recovery import recover_sqlite_instance
from cgimg.sizes import HTTP_SIZE_PRESETS, resolve_size
from cgimg.super_resolution import SuperResolutionError

def _image_route(request: Request) -> str | None:
    return IMAGE_ROUTES.get(getattr(request.scope.get("route"), "path", None))


class ImageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    _sub2api_request_id: str | None = PrivateAttr(default=None)
    _deadline: float | None = PrivateAttr(default=None)
    _dispatch_outcome: DispatchOutcome | None = PrivateAttr(default=None)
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
        value = HTTP_SIZE_PRESETS.get(value.strip().replace(" ", ""), value)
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


def _result_failure(spec: ResultErrorSpec = GENERATION_FAILED) -> HTTPException:
    return HTTPException(spec.status, {"code": spec.code, "message": spec.message, "param": spec.param})


def _track_release_requests(app):
    async def tracked(scope, receive, send):
        if scope["type"] != "http":
            return await app(scope, receive, send)
        # Hold admissions through response sending, including streaming and disconnect.
        with ExitStack() as exits:
            scope["cgimg.release_exits"] = exits
            await app(scope, receive, send)

    return tracked


def create_app(api_key: str, max_concurrency: int = 4, *, management=None, batch_concurrency: int = 4,
               admission_wait_secs: int = 0, batch_two_canary_percent: int = 0,
               release_gate=None, local_release_control: bool = False,
               maintenance_enabled: bool = True, sqlite_reader: SqliteLedger | None = None,
               sqlite_writer: SqliteLedger | None = None) -> FastAPI:
    if len(api_key) < 24:
        raise RuntimeError("CGIMG_API_KEY_FILE must contain a key of at least 24 characters")
    if sqlite_reader is not None and release_gate is not None:
        raise RuntimeError("SQLite acceptance cannot start the JSON release controller")
    if sqlite_writer is not None:
        if sqlite_writer._write_gate is None or sqlite_reader is not None or release_gate is not None:
            raise RuntimeError("SQLite write acceptance requires a separate guarded ledger")
        release_gate = sqlite_writer._write_gate
    sqlite_store = sqlite_reader or sqlite_writer
    dispatch_backend = {}
    if sqlite_writer is not None:
        dispatch_backend = {"sqlite_ledger": sqlite_writer,
                            "run_claimed": partial(http_dispatch.run_sqlite_generation, sqlite_writer)}
    dispatcher = Dispatcher(max_concurrency=max_concurrency, batch_concurrency=batch_concurrency,
                            admission_wait_secs=admission_wait_secs, batch_two_canary_percent=batch_two_canary_percent,
                            **dispatch_backend)
    maintenance = (Maintenance(release_gate, sqlite_writer=sqlite_writer)
                   if management and maintenance_enabled and sqlite_reader is None else None)

    def shutdown():
        clean = False
        try:
            try:
                maintenance_clean = maintenance is None or maintenance.close()
            finally:
                dispatcher_clean = dispatcher.close()
            clean = maintenance_clean and dispatcher_clean
        finally:
            if release_gate is not None and not clean:
                # An incomplete finalizer can still hold the write permission in this process.
                release_gate.shutdown_incomplete = True
        if not clean:
            raise RuntimeError("HTTP worker shutdown incomplete")

    stats = ProtocolStats()

    @asynccontextmanager
    async def lifespan(app):
        limiter = anyio.to_thread.current_default_thread_limiter()
        previous_tokens = limiter.total_tokens
        # Blocking generation requests must not exhaust the framework's default 40.
        limiter.total_tokens = max_concurrency + dispatcher.admission_waiters + 8
        try:
            async with AsyncExitStack() as exits:
                event_log = image_event_log(os.environ.get("CGIMG_IMAGE_EVENT_LOG_DIR"))
                event_directory = exits.enter_context(event_log)
                await exits.enter_async_context(stats.reporting())
                if sqlite_writer is not None:
                    exits.enter_context(recover_sqlite_instance(sqlite_writer))
                if release_gate is not None and local_release_control:
                    control = (ReleaseControl(release_gate, dispatcher, sqlite_ledger=sqlite_writer)
                               if sqlite_writer is not None else ReleaseControl(release_gate, dispatcher))
                    await exits.enter_async_context(control.serve())
                if sqlite_writer is not None or event_directory:
                    await exits.enter_async_context(monitoring(sqlite_writer, event_directory))
                exits.callback(shutdown)
                if maintenance:
                    maintenance.start()
                yield
        finally:
            limiter.total_tokens = previous_tokens

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    if release_gate is not None:
        app.add_middleware(_track_release_requests)
    app.add_middleware(stats.middleware)
    app.state.protocol_stats = stats
    app.state.generate = dispatcher.generate
    app.state.accounts = read_dispatch_pool
    edit_uploads = anyio.CapacityLimiter(1)
    edit_waiters = anyio.CapacityLimiter(min(max_concurrency, 8))
    disconnect_notifications = anyio.CapacityLimiter(1)

    def admit(request: Request):
        if sqlite_reader is not None:
            return False
        # A permit update holds the exclusive lock through fsync. Fail closed
        # during that window so a request cannot block the event loop.
        return release_gate is None or request.scope["cgimg.release_exits"].enter_context(release_gate.enter(wait=False))

    async def authenticate(request: Request):
        actual = request.headers.get("authorization", "").encode()
        expected = ("Bearer " + api_key).encode()
        if not secrets.compare_digest(actual, expected):
            raise failure(401, "invalid_api_key", "Invalid API key.",
                          **{"WWW-Authenticate": "Bearer"})
        if route := _image_route(request):
            started = request.state.image_started_at = time.monotonic()
            request.state.image_deadline = started + int(os.environ.get("CGIMG_TASK_TIMEOUT", "900"))
            request.state.image_route = route
            request.state.image_request_id = request_id(request.headers.get(REQUEST_ID_HEADER))
            request.state.image_case = ImageCase()
            with bind_case(request.state.image_case):
                if not admit(request):
                    raise failure(503, "service_maintenance", "Image service is undergoing maintenance.")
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
        error_code = detail.get("code", "http_error")
        body = {"error": {"param": None, **detail, "type": kind}}
        if _image_route(request) is not None:
            body["summary"] = failed_summary(getattr(request.state, "image_requested", None), error_code)
        response = JSONResponse(body, status_code=exc.status_code, headers=exc.headers)
        # Dependency cleanup can run before the exception handler prepares the response.
        with bind_case(getattr(request.state, "image_case", None)):
            return image_response(request, response, error_code=error_code,
                                  param=safe_field_name(detail.get("param"), ImageRequest.model_fields))

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        return await http_error(request, invalid_image_fields(exc.errors(), ImageRequest.model_fields))

    @app.get("/healthz")
    async def health():
        return {"status": "ok"}

    @app.get("/readyz", dependencies=[Depends(authenticate)])
    def ready():
        if sqlite_reader is not None:
            try:
                http_sqlite_readonly.verify(sqlite_reader)
            except LedgerUnavailable:
                raise failure(503, "account_store_unavailable", "The image account store is unavailable.") from None
            raise failure(503, "service_maintenance", "Image service is undergoing maintenance.")
        if release_gate is not None and release_gate.snapshot()["mode"] != "running":
            raise failure(503, "service_maintenance", "Image service is undergoing maintenance.")
        try:
            if sqlite_writer is None:
                accounts = app.state.accounts()
                if app.state.accounts is read_dispatch_pool:
                    configured, count = accounts.configured, eligible_account_count(accounts)
                else:
                    configured = count = len(accounts)
            else:
                configured, count = dispatch_readiness(sqlite_writer)
        except (StoreUnavailable, LedgerUnavailable):
            raise failure(503, "account_store_unavailable", "The image account store is unavailable.") from None
        if not configured:
            raise failure(503, "upstream_not_configured", "Import a ChatGPT account first.")
        return {"status": "configured", "accounts": count,
                "max_concurrency": max_concurrency, **dispatcher.activity(),
                "batch_concurrency": dispatcher.batch_concurrency,
                "batch_two_canary_percent": dispatcher.batch_two_canary_percent,
                "admission_wait_secs": dispatcher.admission_wait_secs,
                "note": "Local account presence only; upstream quota is not probed."}

    @app.get(MODELS_PATH, dependencies=[Depends(authenticate)])
    async def models():
        return {"object": "list", "data": [{"id": model, "object": "model",
                "created": 0, "owned_by": "chatgpt-web-image"} for model in IMPLEMENTED_WEB_MODELS]}

    def generate_response(payload: ImageRequest, request: Request):
        request.state.image_case.model = payload.model
        payload._sub2api_request_id = request.state.image_request_id
        payload._deadline = request.state.image_deadline
        request.state.image_requested = payload.n
        request.state.image_stage = "dispatch"
        response = None
        outcome = payload._dispatch_outcome
        try:
            if app.state.accounts is not read_dispatch_pool and not app.state.accounts():
                raise NoAccountsConfigured()
            data = app.state.generate(payload)[:payload.n]
            if outcome.disconnected.is_set():
                # The peer is gone. Do not encode results or record a response as prepared.
                return Response(status_code=204)
            request.state.image_stage = "response"
            if data:
                summary = completed_summary(payload.n, len(data), outcome.stop_reason)
                if payload.stream:
                    event = "image_edit.completed" if isinstance(payload, ImageEditRequest) else "image_generation.completed"
                    response = completed_image_response(data, event, payload.output_format, summary=summary)
                else:
                    # Encode image base64 in this worker thread, keeping the event loop free.
                    response = JSONResponse({"created": int(time.time()), "data": data, "summary": summary})
        except NoAccountsConfigured:
            raise failure(503, "upstream_not_configured", "Import a ChatGPT account first.") from None
        except LedgerUnavailable:
            raise failure(503, "account_store_unavailable", "The image account store is unavailable.") from None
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
            # Only known result reasons may select a public response.
            if isinstance(exc.reason, str) and exc.reason in RESULT_ERRORS:
                raise _result_failure(RESULT_ERRORS[exc.reason]) from None
            raise _result_failure() from None
        except Exception:
            # Upstream exceptions can contain tokens, account names or prompts.
            raise _result_failure() from None
        if response is None:
            raise _result_failure()
        return image_response(request, response, images=len(data))

    async def generate(payload: ImageRequest, request: Request):
        outcome = payload._dispatch_outcome = DispatchOutcome()
        response = error = None
        preparation_finished = False

        async def prepare_response():
            nonlocal response, error, preparation_finished
            try:
                response = await anyio.to_thread.run_sync(generate_response, payload, request)
            except Exception as exc:
                # Propagate the original HTTP exception after the task group exits.
                error = exc
            finally:
                preparation_finished = True
                tasks.cancel_scope.cancel()

        async def stop_dispatch():
            outcome.disconnected.set()
            # A queued request can be asleep on the dispatch condition. Wake
            # it even if all regular blocking-thread slots are occupied.
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(dispatcher.wake_waiters, limiter=disconnect_notifications)

        # Both route handlers have read the body. Release the receive channel before SSE starts.
        # The task group also joins the non-abandoned worker before release admission can exit.
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(prepare_response)
            try:
                while (await request.receive())["type"] != "http.disconnect":
                    pass
                await stop_dispatch()
            except anyio.get_cancelled_exc_class():
                if not preparation_finished and not outcome.disconnected.is_set():
                    await stop_dispatch()
                raise
            except Exception:
                logging.getLogger("uvicorn.error").warning("Image request disconnect monitoring failed")
        if outcome.disconnected.is_set():
            return Response(status_code=204)
        if error is not None:
            raise error
        return response

    async def acquire_edit_slot(deadline):
        try:
            edit_uploads.acquire_nowait()
        except anyio.WouldBlock:
            edit_waiters.acquire_nowait()
            try:
                with anyio.move_on_after(min(0.25, deadline - time.monotonic())) as wait:
                    await edit_uploads.acquire()
                if wait.cancelled_caught:
                    if time.monotonic() >= deadline:
                        raise _request_timeout()
                    raise anyio.WouldBlock
            finally:
                edit_waiters.release()

    async def edit(request: Request):
        deadline = request.state.image_deadline
        queued = time.monotonic()
        if queued >= deadline:
            raise _request_timeout()
        try:
            await acquire_edit_slot(deadline)
        except anyio.WouldBlock:
            CapacityError("Reference upload validation is busy.", reason="edit_upload_busy",
                          max_workers=max_concurrency).log_rejection(request.headers.get(REQUEST_ID_HEADER))
            raise failure(429, "server_busy", "Reference upload validation is busy.",
                          **{"Retry-After": "10"}) from None
        started = time.monotonic()
        request.state.image_stage = "edit_upload"
        reference_count = 0
        try:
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
                                    getattr(request.state, "image_upload_bytes", 0),
                                    wait_ms=round((started - queued) * 1000, 2),
                                    reference_failure=getattr(request.state, "image_reference_failure", None))
        return await generate(payload, request)

    for path, route in IMAGE_ROUTES.items():
        handler = edit if route == "edit" else generate
        app.add_api_route(path, handler, methods=["POST"], dependencies=[Depends(authenticate)])

    if management:
        query = partial(http_sqlite_readonly.query, sqlite_store) if sqlite_store is not None else None
        statistics = partial(http_sqlite_readonly.statistics, sqlite_store) if sqlite_store is not None else None
        receive = partial(http_sqlite_admin.receive, sqlite_writer) if sqlite_writer is not None else None
        http_management_api.mount(app, management, api_key, http_dispatch.cancel_managed,
                                  admit=admit, query=query, receive=receive, statistics=statistics)
    return app


def application() -> FastAPI:
    """Uvicorn factory; keep the gateway key outside the image and environment."""
    key_path = os.environ.get("CGIMG_API_KEY_FILE", "/run/secrets/cgimg_api_key")
    backend = configured_backend()
    ledger = http_sqlite_readonly.configured_ledger(backend)
    return create_app(Path(key_path).read_text(encoding="utf-8").strip(),
                      max_concurrency=int(os.environ.get("CGIMG_MAX_CONCURRENCY", "4")),
                      batch_concurrency=int(os.environ.get("CGIMG_BATCH_CONCURRENCY", "1")),
                      batch_two_canary_percent=int(os.environ.get("CGIMG_BATCH_TWO_CANARY_PERCENT", "0")),
                      admission_wait_secs=int(os.environ.get("CGIMG_ADMISSION_WAIT_SECS", "0")),
                      management=http_management_api.Settings.from_env(),
                      release_gate=service_gate() if backend == JSON else None, local_release_control=True,
                      sqlite_reader=ledger if backend == SQLITE_READONLY else None,
                      sqlite_writer=ledger if backend == SQLITE else None,
                      maintenance_enabled=os.environ.get("CGIMG_HTTP_MAINTENANCE_ENABLED", "1") != "0")
