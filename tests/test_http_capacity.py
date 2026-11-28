"""Real ASGI requests must exceed the framework's default 40 blocking threads."""
import asyncio
from threading import Event, Lock
import time

import httpx
import pytest

from cgimg.http_api import create_app
from cgimg.http_dispatch import Dispatcher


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
