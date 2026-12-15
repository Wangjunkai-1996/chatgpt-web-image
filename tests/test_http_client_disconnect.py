"""Client disconnects stop new waves after the first worker has settled."""
import asyncio
import json
import threading
from contextlib import contextmanager

import httpx
import pytest

from cgimg import http_api
from cgimg.http_dispatch import Dispatcher
from tests.test_http_api import HEADERS, KEY
from tests.test_http_dispatch import accounts
from tests.test_http_edits import picture
from tests.test_http_image_sse import completed_image


@pytest.mark.parametrize(("route", "interruption", "worker_fails"), [
    ("generate", "disconnect", False),
    ("edit", "disconnect", False),
    ("generate", "disconnect", True),
    ("generate", "receive_error", True),
    ("generate", "cancel_task", False),
])
def test_disconnect_keeps_inflight_worker_until_settled(route, interruption, worker_fails, monkeypatch, caplog):
    caplog.set_level("INFO", logger="uvicorn.error")

    async def exercise():
        loop = asyncio.get_running_loop()
        started, interruption_read, released = asyncio.Event(), asyncio.Event(), asyncio.Event()
        finish = threading.Event()
        calls, settled = [], []

        def worker(_, payload):
            calls.append(payload.n)
            if len(calls) == 1:
                loop.call_soon_threadsafe(started.set)
                assert finish.wait(3)
            settled.append(payload.n)
            if worker_fails:
                raise RuntimeError("local worker failure")
            return [completed_image()]

        class Gate:
            @contextmanager
            def enter(self, *, wait):
                try:
                    yield True
                finally:
                    released.set()

        dispatcher = Dispatcher(1, run_image=worker, load_accounts=lambda: accounts(1), batch_concurrency=1)
        monkeypatch.setattr(http_api, "Dispatcher", lambda **kwargs: dispatcher)
        app = http_api.create_app(KEY, max_concurrency=1, batch_concurrency=1, release_gate=Gate())
        if route == "edit":
            request = httpx.Request("POST", "http://test/v2/images/edits", headers=HEADERS,
                                    data={"prompt": "local test", "n": "3", "stream": "true"},
                                    files={"image": ("ref.png", picture(), "image/png")})
        else:
            request = httpx.Request("POST", "http://test/v2/images/generations", headers=HEADERS,
                                    json={"prompt": "local test", "n": 3})
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "method": "POST",
                 "path": request.url.path, "headers": [(name.lower(), value) for name, value in request.headers.raw],
                 "query_string": b""}
        incoming = asyncio.Queue()
        await incoming.put({"type": "http.request", "body": request.read()})
        sent = []

        async def receive():
            message = await incoming.get()
            if isinstance(message, OSError):
                interruption_read.set()
                raise message
            if message["type"] == "http.disconnect":
                interruption_read.set()
            return message

        async def send(message):
            sent.append(message)

        async with app.router.lifespan_context(app):
            task = asyncio.create_task(app(scope, receive, send))
            try:
                await asyncio.wait_for(started.wait(), 2)
                if interruption == "cancel_task":
                    task.cancel()
                    done, _ = await asyncio.wait({task}, timeout=0.05)
                    assert not done
                else:
                    message = ({"type": "http.disconnect"} if interruption == "disconnect"
                               else OSError("local receive failure"))
                    await incoming.put(message)
                    await asyncio.wait_for(interruption_read.wait(), 2)
                assert dispatcher.active_count == 1
                assert settled == []
                assert not released.is_set()
            finally:
                finish.set()
                if interruption == "cancel_task":
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 2)
                else:
                    await asyncio.wait_for(task, 2)
            assert calls == settled == [1]
            assert released.is_set()
            assert dispatcher.activity() == {"active_images": 0, "active_image_requests": 0,
                                             "waiting_image_requests": 0}
            row = app.state.protocol_stats.snapshot()["routes"][f"v2.{route}"]
            if interruption == "disconnect":
                assert sent[-1]["body"] == b""
                assert row["outcomes"] == {"disconnect": 1}
            elif interruption == "receive_error":
                assert sent[0]["status"] == 502
                assert json.loads(sent[-1]["body"])["error"]["code"] == "image_generation_failed"
                assert row["outcomes"] == {"5xx": 1}
            else:
                assert not sent
                assert row["outcomes"] == {"incomplete": 1}

    asyncio.run(exercise())
    admissions = [json.loads(record.getMessage()) for record in caplog.records
                  if record.getMessage().startswith('{"event":"image_request_admission"')]
    admission, = admissions
    if interruption in ("disconnect", "cancel_task"):
        assert admission["stop_reason"] == ("worker_failed" if worker_fails else "client_disconnected")
        assert not any(record.getMessage().startswith('{"event":"image_request_result"') for record in caplog.records)


def test_disconnect_releases_admission_queue_while_slot_is_busy(monkeypatch):
    async def exercise():
        loop = asyncio.get_running_loop()
        started, waiting = asyncio.Event(), asyncio.Event()
        finish = threading.Event()
        calls = []

        def worker(_, payload):
            calls.append(payload.prompt)
            loop.call_soon_threadsafe(started.set)
            assert finish.wait(4)
            return [completed_image()]

        dispatcher = Dispatcher(1, run_image=worker, load_accounts=lambda: accounts(1),
                                batch_concurrency=1, admission_wait_secs=30)
        wait_for_slot = dispatcher._lock.wait

        def observe_slot_wait(timeout=None):
            loop.call_soon_threadsafe(waiting.set)
            return wait_for_slot(timeout)

        monkeypatch.setattr(dispatcher._lock, "wait", observe_slot_wait)
        monkeypatch.setattr(http_api, "Dispatcher", lambda **kwargs: dispatcher)
        app = http_api.create_app(KEY, max_concurrency=1, batch_concurrency=1, admission_wait_secs=30)
        request = httpx.Request("POST", "http://test/v2/images/generations", headers=HEADERS,
                                json={"prompt": "waiting"})
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "method": "POST",
                 "path": request.url.path, "headers": [(name.lower(), value) for name, value in request.headers.raw],
                 "query_string": b""}
        incoming = asyncio.Queue()
        await incoming.put({"type": "http.request", "body": request.read()})

        async def receive():
            await started.wait()
            return await incoming.get()

        async def send(_):
            pass

        async with app.router.lifespan_context(app):
            active = asyncio.create_task(asyncio.to_thread(dispatcher.generate, http_api.ImageRequest(prompt="active")))
            queued = asyncio.create_task(app(scope, receive, send))
            try:
                await asyncio.wait_for(started.wait(), 2)
                await asyncio.wait_for(waiting.wait(), 2)
                assert dispatcher.activity()["waiting_image_requests"] == 1
                await incoming.put({"type": "http.disconnect"})
                done, _ = await asyncio.wait({queued}, timeout=1)
                assert queued in done, "disconnect did not wake the queued request"
                await queued
                assert dispatcher.activity() == {"active_images": 1, "active_image_requests": 1,
                                                 "waiting_image_requests": 0}
            finally:
                finish.set()
                await asyncio.wait_for(asyncio.gather(active, queued), 2)
            assert calls == ["active"]

    asyncio.run(exercise())
