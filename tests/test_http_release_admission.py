"""Exercise release admission using local HTTP and ASGI requests."""
import asyncio
from contextlib import contextmanager
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect

from cgimg import http_api, http_management_api
from tests.test_http_api import HEADERS, KEY
from tests.test_http_edits import picture
from tests.test_http_image_sse import completed_image
from tests.test_http_image_v2 import post


class Gate:
    def __init__(self, *, accepting=True):
        self.accepting = accepting
        self.active = 0
        self.checks = 0

    @contextmanager
    def enter(self):
        self.checks += 1
        if not self.accepting:
            yield False
            return
        self.active += 1
        try:
            yield True
        finally:
            self.active -= 1


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("route", ["generate", "edit"])
def test_image_maintenance_rejects_after_authentication_before_work(version, route, monkeypatch, caplog):
    gate = Gate(accepting=False)
    app = http_api.create_app(KEY, enable_v2=True, release_gate=gate)
    app.state.generate = lambda _: pytest.fail("maintenance request reached dispatch")

    async def unexpected_upload(*_args):
        pytest.fail("maintenance request reached upload")

    monkeypatch.setattr(http_api, "read_edit_request", unexpected_upload)
    caplog.set_level("INFO", logger="uvicorn.error")
    client = TestClient(app)
    assert post(client, version, route, headers={}).status_code == 401
    assert client.get(f"/v{version}/models", headers=HEADERS).status_code == 200
    assert client.get("/healthz").status_code == 200
    assert gate.checks == 0

    response = post(client, version, route, stream=True)
    assert response.status_code == 503
    assert response.headers["content-type"] == "application/json"
    body = response.json()
    assert body["error"]["code"] == "service_maintenance"
    if version == 2:
        assert body["summary"] == {"outcome": "failed", "requested_images": None,
                                   "response_images": 0, "reason": "service_maintenance"}
    else:
        assert set(body) == {"error"}
    event, = [json.loads(record.getMessage()) for record in caplog.records
              if record.getMessage().startswith('{"event":"image_request_result"')]
    assert (event["http_status"], event["error_code"]) == (503, "service_maintenance")
    assert (gate.checks, gate.active) == (1, 0)


def test_management_maintenance_rejects_before_command_read_and_allows_status(monkeypatch, tmp_path):
    gate = Gate(accepting=False)
    settings = http_management_api.Settings("m" * 32, "source", "target", None)
    app = http_api.create_app(KEY, management=settings, release_gate=gate)
    path = "/internal/accounts/source/7"
    headers = {"Authorization": "Bearer " + settings.key}
    account_dir = tmp_path / "accounts"
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(account_dir))

    async def read_command(_):
        assert gate.active == 1
        raise http_management_api.managed.ProtocolError(422, "invalid_payload")

    monkeypatch.setattr(http_management_api, "_read_command", read_command)
    client = TestClient(app)
    assert client.put(path, headers=HEADERS).status_code == 401
    assert client.put("/internal/accounts/unauthorized/7", headers=headers).status_code == 403
    assert client.get("/internal/accounts?source_instance=source&account_id=7", headers=headers).json() == {
        "target_instance": "target", "row": None,
    }
    assert not account_dir.exists()
    assert gate.checks == 0

    rejected = client.put(path, headers=headers)
    assert rejected.status_code == 503
    assert rejected.json() == {"code": "service_maintenance"}
    assert rejected.headers["cache-control"] == "no-store"
    gate.accepting = True
    assert client.put(path, headers=headers).status_code == 422
    assert (gate.checks, gate.active) == (2, 0)


def test_admitted_edit_leaves_on_upload_disconnect():
    async def exercise():
        gate = Gate()
        app = http_api.create_app(KEY, release_gate=gate)
        app.state.accounts = lambda: [object()]
        app.state.generate = lambda _: pytest.fail("disconnected edit reached dispatch")
        path = "/v1/images/edits"
        scope = {"type": "http", "method": "POST", "path": path, "query_string": b"", "headers": [
            (b"authorization", HEADERS["Authorization"].encode()),
            (b"content-type", b"multipart/form-data; boundary=boundary"),
        ]}
        part = (b'--boundary\r\nContent-Disposition: form-data; name="image"; filename="ref.png"\r\n'
                b'Content-Type: image/png\r\n\r\n' + picture())
        incoming = iter([{"type": "http.request", "body": part, "more_body": True}, {"type": "http.disconnect"}])

        async def receive():
            assert gate.active == 1
            return next(incoming)

        async def send(_message):
            pass

        with pytest.raises(ClientDisconnect):
            await app(scope, receive, send)
        assert (gate.checks, gate.active) == (1, 0)
        app.state.generate = lambda _: [completed_image()]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            followup = await client.post(path, headers=HEADERS, data={"prompt": "Next image"},
                                         files={"image": ("ref.png", picture(), "image/png")})
        assert followup.status_code == 200
        assert (gate.checks, gate.active) == (2, 0)

    asyncio.run(asyncio.wait_for(exercise(), 5))


@pytest.mark.parametrize("delivery", ["json", "sse", "disconnect"])
def test_admitted_request_stays_active_during_send(delivery):
    async def exercise():
        gate = Gate()
        app = http_api.create_app(KEY, release_gate=gate)
        app.state.accounts = lambda: [object()]
        stalled, finish = asyncio.Event(), asyncio.Event()
        incoming = asyncio.Queue()
        await incoming.put({"type": "http.request", "body": json.dumps({
            "prompt": "Synthetic image", "stream": delivery != "json",
        }).encode()})
        path = "/v1/images/generations"
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "method": "POST",
                 "path": path, "query_string": b"", "headers": [
                     (b"authorization", HEADERS["Authorization"].encode()), (b"content-type", b"application/json"),
                 ]}
        statuses = []

        def generate(_):
            assert gate.active == 1
            return [completed_image()]

        async def send(message):
            if message["type"] == "http.response.start":
                statuses.append(message["status"])
            elif delivery == "disconnect" or not message.get("more_body"):
                assert gate.active == 1
                stalled.set()
                await finish.wait()

        app.state.generate = generate
        request = asyncio.create_task(app(scope, incoming.get, send))
        try:
            await stalled.wait()
            assert statuses == [200]
            gate.accepting = False
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                following = await client.post(path, headers=HEADERS, json={"prompt": "During drain"})
            assert following.status_code == 503
            assert gate.active == 1
        finally:
            if delivery == "disconnect":
                await incoming.put({"type": "http.disconnect"})
            else:
                finish.set()
            await request
        assert (gate.checks, gate.active) == (2, 0)

    asyncio.run(asyncio.wait_for(exercise(), 5))
