"""Private OpenAI Images adapter for a trusted gateway (one uvicorn worker)."""
from __future__ import annotations

import os
import secrets
import threading
import time
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from cgimg.auth.store import load_accounts
from cgimg.sizes import resolve_size


class ImageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: Literal["gpt-image-2"] = "gpt-image-2"
    prompt: str = Field(min_length=1, max_length=32000)
    n: int = Field(default=1, ge=1, le=4, strict=True)
    size: str = "1:1"
    quality: Literal["auto", "low", "medium", "high"] = "auto"
    response_format: Literal["b64_json"] = "b64_json"
    stream: Literal[False] = False
    output_format: Literal["png"] = "png"
    user: str | None = Field(default=None, max_length=256)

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


def failure(status: int, code: str, message: str, **headers: str) -> HTTPException:
    return HTTPException(status, {"code": code, "message": message}, headers)


def create_app(api_key: str) -> FastAPI:
    if len(api_key) < 24:
        raise RuntimeError("CGIMG_API_KEY_FILE must contain a key of at least 24 characters")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    from cgimg.http_generate import generate_images
    app.state.generate = generate_images
    app.state.accounts = load_accounts
    # ponytail: the upstream pool/model are global; scale only after isolating them.
    generation_lock = threading.Lock()

    def authenticate(request: Request) -> None:
        actual = request.headers.get("authorization", "").encode()
        expected = ("Bearer " + api_key).encode()
        if not secrets.compare_digest(actual, expected):
            raise failure(401, "invalid_api_key", "Invalid API key.",
                          **{"WWW-Authenticate": "Bearer"})

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        detail = exc.detail if isinstance(exc.detail, dict) else {
            "code": "http_error", "message": str(exc.detail)}
        kind = "server_error" if exc.status_code >= 500 else "invalid_request_error"
        return JSONResponse({"error": {**detail, "type": kind, "param": None}},
                            status_code=exc.status_code, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        # Validation errors can include input (prompt or credentials); omit it.
        fields = sorted({str(e["loc"][-1]) for e in exc.errors()})
        return JSONResponse({"error": {"code": "invalid_request",
                            "type": "invalid_request_error", "param": None,
                            "message": "Unsupported or invalid fields: " + ", ".join(fields)}},
                            status_code=400)

    @app.get("/healthz")
    def health():
        return {"status": "ok"}

    @app.get("/readyz", dependencies=[Depends(authenticate)])
    def ready():
        count = len(app.state.accounts())
        if not count:
            raise failure(503, "upstream_not_configured", "Import a ChatGPT account first.")
        return {"status": "configured", "accounts": count,
                "note": "Local account presence only; upstream quota is not probed."}

    @app.get("/v1/models", dependencies=[Depends(authenticate)])
    def models():
        return {"object": "list", "data": [{"id": "gpt-image-2", "object": "model",
                "created": 0, "owned_by": "chatgpt-web-image"}]}

    @app.post("/v1/images/generations", dependencies=[Depends(authenticate)])
    def generate(payload: ImageRequest):
        if not generation_lock.acquire(blocking=False):
            raise failure(429, "server_busy", "One image request is already running.",
                          **{"Retry-After": "10"})
        try:
            if not app.state.accounts():
                raise failure(503, "upstream_not_configured", "Import a ChatGPT account first.")
            try:
                data = app.state.generate(payload)
            except Exception:
                # Upstream exceptions can contain tokens, account names or prompts.
                raise failure(502, "image_generation_failed",
                              "Image generation failed; check account access and quota.") from None
            if not data:
                raise failure(502, "image_generation_failed", "No image was returned.")
            return {"created": int(time.time()), "data": data[:payload.n]}
        finally:
            generation_lock.release()

    return app


def application() -> FastAPI:
    """Uvicorn factory; keep the gateway key outside the image and environment."""
    key_path = os.environ.get("CGIMG_API_KEY_FILE", "/run/secrets/cgimg_api_key")
    return create_app(Path(key_path).read_text(encoding="utf-8").strip())
