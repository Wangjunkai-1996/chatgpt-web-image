"""Observe ASGI messages with synthetic senders and receivers."""
import asyncio
import json

import pytest

from cgimg import http_protocol_stats as protocol


@pytest.mark.parametrize("root_path", ["", "/mounted"])
def test_fixed_routes_include_unmatched_legacy_paths_without_user_data(root_path):
    stats = protocol.ProtocolStats()

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 404})
        await send({"type": "http.response.body", "body": b"private"})

    async def discard(message):
        pass

    async def exercise():
        tracked = stats.middleware(app)
        paths = ("/v1/models/", "/v1/images/edits", "/v1/images/generations", "/v1/private",
                 "/v2/models", "/v2/images/edits", "/v2/images/generations", "/v2/private",
                 "/healthz", "/readyz", "/management/private")
        for path in paths:
            await tracked({"type": "http", "path": root_path + path, "root_path": root_path, "method": "OPTIONS",
                           "query_string": b"private", "headers": [(b"private", b"private")]}, None, discard)
        await tracked({"type": "lifespan"}, None, discard)

    asyncio.run(exercise())
    report = stats.snapshot()
    assert set(report["routes"]) == {"v1.models", "v1.generate", "v1.edit", "v1.other",
                                     "v2.models", "v2.generate", "v2.edit"}
    for row in report["routes"].values():
        assert row == {"entered": 1, "finished": 1, "in_flight": 0, "outcomes": {"404": 1}}
    assert "private" not in json.dumps(report)


@pytest.mark.parametrize("scenario,expected", [
    (200, "2xx"), (307, "3xx"), (401, "4xx"), (502, "5xx"), ("unfinished", "incomplete"),
    ("failure", "error"), ("cancel", "incomplete"), ("upload", "disconnect"), ("send", "disconnect"),
])
def test_stream_and_upload_outcomes_preserve_messages_and_exceptions(scenario, expected):
    stats = protocol.ProtocolStats()
    scope = {"type": "http", "path": "/v2/images/edits"}
    upload = {"type": "http.request", "body": b"private", "more_body": True}
    incoming = iter([upload, {"type": "http.disconnect"}])
    start = {"type": "http.response.start", "status": scenario if isinstance(scenario, int) else 200}
    first = {"type": "http.response.body", "body": b"private", "more_body": True}
    last = {"type": "http.response.body", "body": b"done"}
    sent = []

    async def receive():
        return next(incoming)

    async def send(message):
        if scenario == "send" and message is last:
            raise BrokenPipeError
        sent.append(message)

    async def app(in_scope, read, write):
        assert in_scope is scope and await read() is upload
        if scenario == "upload":
            assert (await read())["type"] == "http.disconnect"
            raise RuntimeError
        await write(start)
        await write(first)
        assert sent[0] is start and sent[1] is first
        assert stats.snapshot()["routes"]["v2.edit"] == {
            "entered": 1, "finished": 0, "in_flight": 1, "outcomes": {},
        }
        if scenario == "failure":
            raise RuntimeError
        if scenario == "cancel":
            raise asyncio.CancelledError
        if scenario != "unfinished":
            await write(last)
            assert sent[-1] is last
            # Servers may signal disconnect on reads after a successful response.
            await read()

    request = stats.middleware(app)(scope, receive, send)
    exceptions = {"failure": RuntimeError, "upload": RuntimeError, "cancel": asyncio.CancelledError,
                  "send": BrokenPipeError}
    if scenario in exceptions:
        with pytest.raises(exceptions[scenario]):
            asyncio.run(request)
    else:
        asyncio.run(request)
    assert stats.snapshot()["routes"]["v2.edit"] == {
        "entered": 1, "finished": 1, "in_flight": 0, "outcomes": {expected: 1},
    }


def test_idle_heartbeat_and_log_gap_do_not_interrupt_service(monkeypatch):
    stats = protocol.ProtocolStats()
    reports = []
    monkeypatch.setattr(protocol, "_INTERVAL", 0.01)

    async def exercise():
        observed = asyncio.Event()
        loop = asyncio.get_running_loop()

        def capture(message, *args):
            report = json.loads(message % args)
            if report["sequence"] == 2:
                raise OSError("log unavailable")
            reports.append(report)
            if report["phase"] == "interval":
                loop.call_soon_threadsafe(observed.set)

        monkeypatch.setattr(protocol._log, "info", capture)
        async with stats.reporting():
            await asyncio.wait_for(observed.wait(), timeout=2)

    asyncio.run(exercise())
    assert [report["sequence"] for report in reports[:2]] == [1, 3]
    assert reports[0]["phase"] == "start" and reports[-1]["phase"] == "stop"
    assert all(report["started_at"] == reports[0]["started_at"] and
               report["window_start"] <= report["window_end"] and
               report["event"] == "image_protocol_stats" for report in reports)
    assert reports[-1]["window_start"] == reports[-2]["window_end"]
