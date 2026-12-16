"""Private management API. The public API key does not grant account access."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import secrets

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from cgimg import http_accounts as store, http_managed as managed
from cgimg.http_sqlite_ledger import LedgerUnavailable

MAX_BODY = 64 * 1024


@dataclass(frozen=True)
class Settings:
    key: str
    source: str
    target: str
    digest_file: Path | None

    @classmethod
    def from_env(cls):
        key_path = os.environ.get("CGIMG_MANAGEMENT_KEY_FILE")
        source = os.environ.get("CGIMG_SOURCE_INSTANCE")
        target = os.environ.get("CGIMG_TARGET_INSTANCE")
        digest = os.environ.get("CGIMG_MANAGEMENT_DIGEST_KEY_FILE")
        if not any((key_path, source, target, digest)):
            return None
        if (not key_path or not source or not target or not managed.INSTANCE.fullmatch(source)
                or not managed.INSTANCE.fullmatch(target)):
            raise RuntimeError("Invalid managed account configuration")
        try:
            key = Path(key_path).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise RuntimeError("Management key is unavailable") from None
        return cls(key, source, target, Path(digest) if digest else None)

    def digest_key(self):
        try:
            key = self.digest_file.read_bytes() if self.digest_file else b""
        except OSError:
            key = b""
        if len(key) < 32:
            raise managed.ProtocolError(503, "digest_key_unavailable")
        return key


def _response(body, status=200):
    headers = {"Cache-Control": "no-store"}
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse(body, status_code=status, headers=headers)


def _forbid_constant(_name):
    raise ValueError


def _integer(value, minimum=0, maximum=managed.MAX_INT):
    if not isinstance(value, str) or not re.fullmatch("[0-9]{1,16}", value):
        raise managed.ProtocolError(400, "invalid_parameters")
    number = int(value)
    if not minimum <= number <= maximum:
        raise managed.ProtocolError(400, "invalid_parameters")
    return number


async def _read_command(request):
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise managed.ProtocolError(415, "unsupported_media_type")
    content_length = request.headers.get("content-length")
    if content_length is not None:
        if not re.fullmatch("[0-9]{1,20}", content_length):
            raise managed.ProtocolError(400, "invalid_parameters")
        if int(content_length) > MAX_BODY:
            raise managed.ProtocolError(413, "body_too_large")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_BODY:
            raise managed.ProtocolError(413, "body_too_large")
        raw.extend(chunk)
    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=store._unique_object,
                          parse_constant=_forbid_constant)
    except (ValueError, UnicodeError, RecursionError):
        raise managed.ProtocolError(400, "invalid_json") from None
    return managed.validate_command(body)


def mount(app, settings, public_key, cancel, *, admit=None, query=None, receive=None, statistics=None):
    if len(settings.key) < 24 or secrets.compare_digest(settings.key.encode(), public_key.encode()):
        raise RuntimeError("Management key must be independent and at least 24 characters")
    auth = ("Bearer " + settings.key).encode()

    def authenticate(request):
        actual = request.headers.getlist("authorization")
        if len(actual) != 1 or not secrets.compare_digest(actual[0].encode(), auth):
            raise managed.ProtocolError(401, "invalid_management_key")

    def authorize_source(source):
        if not isinstance(source, str) or not managed.INSTANCE.fullmatch(source):
            raise managed.ProtocolError(400, "invalid_parameters")
        if source != settings.source:
            raise managed.ProtocolError(403, "source_forbidden")

    @app.put("/internal/accounts/{source_instance}/{account_id}")
    async def put_account(request: Request):
        try:
            authenticate(request)
            receive_command = managed.receive if receive is None else receive
            source = request.path_params["source_instance"]
            authorize_source(source)
            account = _integer(request.path_params["account_id"], minimum=1)
            if admit is not None and not admit(request):
                raise managed.ProtocolError(503, "service_maintenance")
            command = await _read_command(request)
            if command["expected_target_instance"] != settings.target:
                raise managed.ProtocolError(409, "target_instance_mismatch")
            key = await run_in_threadpool(settings.digest_key)
            status, result = await run_in_threadpool(
                receive_command, source, account, command, key, cancel, envelope=True,
            )
            return _response({"target_instance": settings.target, **result}, status)
        except managed.ProtocolError as exc:
            return _response({"code": exc.code}, exc.status)
        except (OSError, store.StoreUnavailable, LedgerUnavailable):
            return _response({"code": "account_store_unavailable"}, 503)

    @app.get("/internal/accounts")
    async def get_accounts(request: Request):
        try:
            authenticate(request)
            read_accounts = managed.query if query is None else query
            pairs = request.query_params.multi_items()
            params = dict(pairs)
            if len(pairs) != len(params):
                raise managed.ProtocolError(400, "invalid_parameters")
            source = params.get("source_instance")
            authorize_source(source)
            if params.keys() == {"source_instance", "account_id"}:
                point = _integer(params["account_id"], minimum=1)
                result = await run_in_threadpool(read_accounts, source, point)
            elif params.keys() == {"source_instance", "after_account_id", "limit"}:
                after = _integer(params["after_account_id"])
                limit = _integer(params["limit"], minimum=1, maximum=100)
                result = await run_in_threadpool(read_accounts, source, None, after, limit)
            elif statistics is not None and params == {"source_instance": source, "report": "statistics"}:
                result = await run_in_threadpool(statistics, source)
            else:
                raise managed.ProtocolError(400, "invalid_parameters")
            return _response({"target_instance": settings.target, **result})
        except managed.ProtocolError as exc:
            return _response({"code": exc.code}, exc.status)
        except (OSError, store.StoreUnavailable, LedgerUnavailable):
            return _response({"code": "account_store_unavailable"}, 503)
