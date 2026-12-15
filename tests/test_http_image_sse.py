"""Private v2 image stream contracts with in-process workers and ASGI transport."""
import asyncio
import base64
import io
import json
import random
import threading

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from cgimg.http_api import create_app
from tests.test_http_api import HEADERS, IMAGE, KEY, api, post
from tests.test_http_edits import picture, post as edit


def completed_image(fmt="png", color="red"):
    raw = picture(fmt.upper(), animated=fmt == "gif", color=color)
    return {"b64_json": base64.b64encode(raw).decode("ascii"), "size": "4x4", "output_format": fmt}


def assert_completed(response, event_type, images, *, summary):
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == "text/event-stream"
    assert "no-cache" in response.headers["cache-control"]
    blocks = response.content.replace(b"\r\n", b"\n").decode().split("\n\n")
    assert blocks[-2:] == ["data: [DONE]", ""]
    event, data = blocks.pop(-3).splitlines()
    assert event == "event: image_batch.completed"
    assert data.startswith("data: ")
    assert json.loads(data[6:]) == {"type": "image_batch.completed", "summary": summary}
    assert len(blocks) == len(images) + 2
    for block, image in zip(blocks, images):
        event, data = block.splitlines()
        assert event == f"event: {event_type}"
        assert data.startswith("data: ")
        payload = json.loads(data.removeprefix("data: "))
        assert type(payload.pop("created_at")) is int
        assert payload == {"type": event_type, **image}


@pytest.mark.parametrize("fields", [{}, {"stream": False}, {"stream": 0}, {"stream": 0.0, "partial_images": 0}])
def test_json_mode_is_selected_by_stream_field(api, fields):
    _, client = api
    client.headers["Accept"] = "text/event-stream"
    response = post(client, **fields)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json()["data"] == [IMAGE]


@pytest.mark.parametrize("route,fmt,count", [("generation", "png", 1), ("generation", "png", 4),
                                             ("edit", "gif", 1)])
def test_sse_delivers_one_event_per_finished_image(api, route, fmt, count):
    app, client = api
    images = [completed_image(fmt, color) for color in ("red", "blue", "green", "yellow")[:count]]
    calls = []
    app.state.generate = lambda payload: calls.append(payload) or images
    if route == "edit":
        response = edit(client, headers=HEADERS, fields={"model": "gpt-image-2.6-flare", "stream": "true",
                                                         "partial_images": "0", "output_format": fmt})
        assert_completed(response, "image_edit.completed", images, summary={
            "outcome": "complete", "requested_images": 1, "response_images": 1, "reason": None,
        })
    else:
        fields = {"partial_images": 0} if count == 4 else {}
        response = post(client, stream=True, n=4, **fields)
        assert_completed(response, "image_generation.completed", images, summary={
            "outcome": "complete" if count == 4 else "partial", "requested_images": 4,
            "response_images": count, "reason": None if count == 4 else "unknown",
        })
    assert len(calls) == 1
    assert calls[0].stream is True


def test_png_spanning_transport_chunks_remains_one_sse_event():
    pixels = random.Random(7).randbytes(256 * 256 * 3)
    buffer = io.BytesIO()
    Image.frombytes("RGB", (256, 256), pixels).save(buffer, format="PNG", compress_level=0)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    assert len(encoded) > 256 * 1024 and "+" in encoded and "/" in encoded and encoded.endswith("=")
    result = {"size": "256x256", "output_format": "png", "b64_json": encoded}
    app = create_app(KEY)
    app.state.accounts = lambda: [object()]
    app.state.generate = lambda payload: [result]
    chunk_sizes = []

    async def observed_app(scope, receive, send):
        async def observe(message):
            if message["type"] == "http.response.body":
                chunk_sizes.append(len(message["body"]))
            await send(message)

        await app(scope, receive, observe)

    with TestClient(observed_app) as client:
        response = client.post("/v2/images/generations", headers=HEADERS,
                               json={"prompt": "local", "stream": True})
    assert max(chunk_sizes) < len(encoded)
    summary = {"outcome": "complete", "requested_images": 1, "response_images": 1, "reason": None}
    assert_completed(response, "image_generation.completed", [result], summary=summary)


@pytest.mark.parametrize("route", ["generation", "edit"])
def test_preview_request_is_identified_without_dispatch(api, route):
    app, client = api
    app.state.generate = lambda payload: pytest.fail("invalid preview request reached the worker")
    if route == "edit":
        response = edit(client, headers=HEADERS, fields={"stream": "true", "partial_images": "1"})
    else:
        response = post(client, stream=True, partial_images=1)
    assert response.status_code == 400
    assert response.json()["error"]["param"] == "partial_images"


@pytest.mark.parametrize("broken", [
    [],
    [completed_image(), {"b64_json": "private-worker-output"}],
    [completed_image(), {**completed_image(), "b64_json": 'QUJD\n\n\"='}],
    [{**completed_image(), "size": "4x0"}],
    [{**completed_image(), "output_format": "gif"}],
])
def test_entire_batch_is_checked_before_sending_stream_headers(api, broken):
    app, client = api
    calls = []
    app.state.generate = lambda payload: calls.append(payload) or broken
    response = post(client, stream=True, n=2)
    assert response.status_code == 502
    assert response.headers["content-type"] == "application/json"
    assert response.json()["error"]["code"] == "image_generation_failed"
    assert "private-worker-output" not in response.text
    assert len(calls) == 1


@pytest.mark.parametrize("disconnect_after", [1, 2])
def test_late_headers_and_disconnect_under_backpressure(disconnect_after, caplog):
    caplog.set_level("INFO", logger="uvicorn.error")

    async def exercise():
        app = create_app(KEY)
        app.state.accounts = lambda: [object()]
        started, stopped_reading = asyncio.Event(), asyncio.Event()
        finish_generation = threading.Event()
        loop = asyncio.get_running_loop()
        calls = []

        def generate(payload):
            calls.append(payload)
            loop.call_soon_threadsafe(started.set)
            assert finish_generation.wait(3)
            return [completed_image(), completed_image()]

        app.state.generate = generate
        incoming = asyncio.Queue()
        payload = {"prompt": "local", "stream": True, "n": 4}
        await incoming.put({"type": "http.request", "body": json.dumps(payload).encode()})
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "method": "POST",
                 "path": "/v2/images/generations", "query_string": b"",
                 "headers": [(b"authorization", HEADERS["Authorization"].encode()),
                             (b"content-type", b"application/json")]}
        statuses, body = [], bytearray()

        async def send(message):
            if message["type"] == "http.response.start":
                statuses.append(message["status"])
                return
            body.extend(message["body"])
            if body.replace(b"\r\n", b"\n").count(b"\n\n") >= disconnect_after:
                stopped_reading.set()
                await asyncio.Event().wait()  # The reader stays blocked until ASGI disconnect cancels this send.

        async with app.router.lifespan_context(app):
            request = asyncio.create_task(app(scope, incoming.get, send))
            try:
                await started.wait()
                assert statuses == []
                finish_generation.set()
                await stopped_reading.wait()
                assert statuses == [200]
                assert not request.done()
                assert body.replace(b"\r\n", b"\n").count(b"\n\n") == disconnect_after
                assert b"[DONE]" not in body
            finally:
                finish_generation.set()
                await incoming.put({"type": "http.disconnect"})
                await request
            assert len(calls) == 1
            row = app.state.protocol_stats.snapshot()["routes"]["v2.generate"]
            assert row["outcomes"] == {"disconnect": 1}
            assert sum(r.getMessage().startswith('{"event":"image_request_result"') for r in caplog.records) == 1
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                followup = await client.post(scope["path"], headers=HEADERS, json={"prompt": "next"})
            assert followup.status_code == 200
            assert len(calls) == 2

    asyncio.run(asyncio.wait_for(exercise(), 5))
