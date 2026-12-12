"""Real ASGI requests must exceed the framework's default 40 blocking threads."""
import asyncio
import json
from threading import Event, Lock
import time

import httpx
import pytest

from cgimg.http_api import application, create_app
from cgimg.http_dispatch import Dispatcher
from cgimg.http_image_trace import REQUEST_ID_HEADER


KEY = "capacity-test-key-with-no-production-use"
HEADERS = {"Authorization": "Bearer " + KEY}


def test_128_http_requests_keep_health_responsive_and_reject_overflow():
    rows = [{"_cgimg_http_id": str(i), "user_id": f"fake-{i}",
             "access_token": f"fake-token-{i}"} for i in range(128)]
    entered, release, guard = Event(), Event(), Lock()
    calls, active = [], set()

    def run_image(account_id, payload):
        assert payload.n == 1
        with guard:
            assert account_id not in active
            calls.append(account_id)
            active.add(account_id)
            if len(active) == 128:
                entered.set()
        try:
            assert release.wait(8), "capacity test did not release workers"
            return [{"b64_json": "cG5n"}]
        finally:
            with guard:
                active.remove(account_id)

    dispatcher = Dispatcher(128, run_image=run_image, load_accounts=lambda: rows)
    app = create_app(KEY, max_concurrency=128)
    app.state.accounts = lambda: rows
    app.state.generate = dispatcher.generate

    async def exercise():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                async def generate():
                    return await client.post("/v1/images/generations", headers=HEADERS,
                                             json={"prompt": "local test", "n": 1})

                requests = [asyncio.create_task(generate()) for _ in range(128)]
                try:
                    async with asyncio.timeout(4):
                        while not entered.is_set():
                            await asyncio.sleep(0.01)
                    assert dispatcher.active_count == 128
                    started = time.monotonic()
                    health = await asyncio.wait_for(client.get("/healthz"), 2)
                    assert time.monotonic() - started < 2
                    assert health.status_code == 200 and health.json() == {"status": "ok"}
                    models = await asyncio.wait_for(client.get("/v1/models", headers=HEADERS), 2)
                    assert models.status_code == 200
                    overflow = await asyncio.wait_for(generate(), 2)
                    assert overflow.status_code == 429
                    assert overflow.headers["Retry-After"] == "10"
                    with guard:
                        assert len(active) == len(calls) == 128
                        assert len(set(calls)) == 128
                finally:
                    release.set()
                    results = await asyncio.wait_for(asyncio.gather(*requests), 4)
                assert all(result.status_code == 200 for result in results)
                assert all(result.json()["data"] == [{"b64_json": "cG5n"}] for result in results)
                assert dispatcher.active_count == 0

    try:
        asyncio.run(exercise())
    finally:
        release.set()
        dispatcher.close()


def test_capacity_above_128_is_rejected():
    with pytest.raises(ValueError, match="between 1 and 128"):
        create_app(KEY, max_concurrency=129)


@pytest.mark.parametrize(("setting", "expected"), [(None, 1), ("2", 2), ("4", 4), ("0", None), ("5", None)])
def test_runtime_image_batch_concurrency(monkeypatch, tmp_path, setting, expected):
    from fastapi.testclient import TestClient

    key_file = tmp_path / "api-key"
    key_file.write_text(KEY)
    monkeypatch.setenv("CGIMG_API_KEY_FILE", str(key_file))
    monkeypatch.setenv("CGIMG_MAX_CONCURRENCY", "4")
    if setting is None:
        monkeypatch.delenv("CGIMG_BATCH_CONCURRENCY", raising=False)
    else:
        monkeypatch.setenv("CGIMG_BATCH_CONCURRENCY", setting)
    if expected is None:
        with pytest.raises(ValueError, match="CGIMG_BATCH_CONCURRENCY must be between 1 and 4"):
            application()
        return
    app = application()
    app.state.accounts = lambda: [{}]
    with TestClient(app) as client:
        ready = client.get("/readyz", headers=HEADERS).json()
        assert ready["batch_concurrency"] == expected
        assert ready["max_concurrency"] == 4


@pytest.mark.parametrize(("setting", "expected"), [(None, 0), ("37", 37), ("100", 100), ("-1", None), ("101", None)])
def test_runtime_batch_two_canary_percent(monkeypatch, tmp_path, setting, expected):
    from fastapi.testclient import TestClient

    key_file = tmp_path / "api-key"
    key_file.write_text(KEY)
    monkeypatch.setenv("CGIMG_API_KEY_FILE", str(key_file))
    if setting is None:
        monkeypatch.delenv("CGIMG_BATCH_TWO_CANARY_PERCENT", raising=False)
    else:
        monkeypatch.setenv("CGIMG_BATCH_TWO_CANARY_PERCENT", setting)
    if expected is None:
        with pytest.raises(ValueError, match="CGIMG_BATCH_TWO_CANARY_PERCENT must be between 0 and 100"):
            application()
        return
    app = application()
    app.state.accounts = lambda: [{}]
    with TestClient(app) as client:
        assert client.get("/readyz", headers=HEADERS).json()["batch_two_canary_percent"] == expected


@pytest.mark.parametrize("result", ["success", "request_timeout", "admission_timeout"])
def test_initial_wait_preserves_health_and_shared_deadline(monkeypatch, caplog, result):
    from cgimg import http_api

    caplog.set_level("INFO", logger="uvicorn.error")
    request_ids = [f"52ea5dea-a5c6-11ef-9ab2-325096b39f0{i}" for i in range(3)]
    rows = [{"_cgimg_http_id": "a", "user_id": "fake", "access_token": "test"}]
    entered, release = Event(), Event()

    def run_image(account_id, payload):
        entered.set()
        assert release.wait(5), "capacity test did not release worker"
        return [{"b64_json": "cG5n"}]

    admission_wait_secs = 1 if result == "admission_timeout" else 5
    dispatcher = Dispatcher(1, run_image=run_image, load_accounts=lambda: rows,
                            batch_concurrency=1, admission_wait_secs=admission_wait_secs)
    monkeypatch.setattr(http_api, "Dispatcher", lambda **kwargs: dispatcher)
    monkeypatch.setenv("CGIMG_TASK_TIMEOUT", "1" if result == "request_timeout" else "10")
    app = create_app(KEY, max_concurrency=1, batch_concurrency=1, admission_wait_secs=admission_wait_secs)
    app.state.accounts = lambda: rows

    async def exercise():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                async def generate(index):
                    headers = {**HEADERS, REQUEST_ID_HEADER: request_ids[index]}
                    return await client.post("/v1/images/generations", headers=headers,
                                             json={"prompt": "local test", "n": 1})

                async def ready():
                    response = await client.get("/readyz", headers=HEADERS)
                    assert response.status_code == 200
                    return response.json()

                first = asyncio.create_task(generate(0))
                second = None
                try:
                    async with asyncio.timeout(2):
                        while not entered.is_set():
                            await asyncio.sleep(0.01)
                        second = asyncio.create_task(generate(1))
                        while (await ready())["waiting_image_requests"] == 0:
                            await asyncio.sleep(0.01)
                    assert (await client.get("/healthz")).json() == {"status": "ok"}
                    status = await ready()
                    assert status["active_images"] == 1
                    assert status["active_image_requests"] == 2
                    assert status["admission_wait_secs"] == admission_wait_secs
                    assert not second.done()
                    overflow = await asyncio.wait_for(generate(2), 0.5)
                    assert overflow.status_code == 429
                    if result == "request_timeout":
                        response = await asyncio.wait_for(second, 2)
                        assert response.status_code == 504
                        assert response.json()["error"]["code"] == "image_request_timeout"
                        assert (await ready())["waiting_image_requests"] == 0
                    elif result == "admission_timeout":
                        assert (await asyncio.wait_for(second, 2)).status_code == 429
                    else:
                        release.set()
                        assert (await asyncio.wait_for(second, 2)).status_code == 200
                finally:
                    release.set()
                    pending = [request for request in (first, second) if request is not None]
                    await asyncio.wait_for(asyncio.gather(*pending), 2)
                assert first.result().status_code == 200
                assert (await ready())["active_image_requests"] == 0

    asyncio.run(exercise())
    events = {entry["sub2api_request_id"]: entry for record in caplog.records
              if record.getMessage().startswith('{"event":"image_request_admission"')
              for entry in (json.loads(record.getMessage()),)}
    first, second, overflow = (events[identifier] for identifier in request_ids)
    assert first["initial_wait_ms"] == overflow["initial_wait_ms"] == 0
    assert second["initial_wait_ms"] > 0
    assert second["max_wave_size"] == (1 if result == "success" else 0)
    assert overflow["max_wave_size"] == 0 and overflow["cohort"] == "ineligible"
