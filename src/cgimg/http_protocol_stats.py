"""Bounded HTTP protocol counters, independent of routing and business events."""
import asyncio
import json
import logging
import time
from collections import Counter
from contextlib import asynccontextmanager, suppress
from threading import Lock

from starlette.routing import get_route_path


IMAGE_ROUTES = {
    "/v1/images/generations": ("generate", 1),
    "/v1/images/edits": ("edit", 1),
    "/v2/images/generations": ("generate", 2),
    "/v2/images/edits": ("edit", 2),
}
MODEL_ROUTES = {"/v1/models": 1, "/v2/models": 2}
_LABELS = {path: f"v{version}.{operation}" for path, (operation, version) in IMAGE_ROUTES.items()}
_LABELS.update({path: f"v{version}.models" for path, version in MODEL_ROUTES.items()})
_INTERVAL = 60
_log = logging.getLogger("uvicorn.error")


class ProtocolStats:
    def __init__(self):
        self._lock = Lock()
        self._entered = Counter()
        self._outcomes = {label: Counter() for label in (*_LABELS.values(), "v1.other")}
        self._started = self._window = time.time()
        self._sequence = 0

    def middleware(self, app):
        async def tracked(scope, receive, send):
            if scope["type"] != "http":
                return await app(scope, receive, send)
            path = get_route_path(scope).removesuffix("/")
            label = _LABELS.get(path)
            if label is None:
                if path != "/v1" and not path.startswith("/v1/"):
                    return await app(scope, receive, send)
                label = "v1.other"
            with self._lock:
                self._entered[label] += 1

            status = None
            finished = disconnected = False
            outcome = "incomplete"

            async def read():
                nonlocal disconnected
                message = await receive()
                # After the final body, servers can signal disconnect on any read.
                if message["type"] == "http.disconnect" and not finished:
                    disconnected = True
                return message

            async def write(message):
                nonlocal status, finished, disconnected
                try:
                    await send(message)
                except OSError:
                    disconnected = True
                    raise
                if message["type"] == "http.response.start":
                    status = message["status"]
                if message["type"] == "http.response.body" and not message.get("more_body", False):
                    finished = True

            try:
                await app(scope, read, write)
                if finished and isinstance(status, int) and 200 <= status < 600:
                    outcome = "404" if status == 404 else f"{status // 100}xx"
            except Exception:
                outcome = "error"
                raise
            finally:
                with self._lock:
                    self._outcomes[label]["disconnect" if disconnected else outcome] += 1

        return tracked

    def snapshot(self):
        """Read cumulative totals without advancing the periodic report window."""
        with self._lock:
            routes = {}
            for label, outcomes in self._outcomes.items():
                entered, finished = self._entered[label], outcomes.total()
                routes[label] = {"entered": entered, "finished": finished, "in_flight": entered - finished,
                                 "outcomes": dict(outcomes)}
            return {"event": "image_protocol_stats", "phase": "snapshot", "sequence": self._sequence,
                    "started_at": self._started, "window_start": self._window, "window_end": time.time(),
                    "routes": routes}

    async def _emit(self, phase):
        # Advance even on failed writes so missing observations leave a sequence gap.
        self._sequence += 1
        with suppress(Exception):
            report = self.snapshot()
            report["phase"] = phase
            self._window = report["window_end"]
            await asyncio.to_thread(_log.info, "%s", json.dumps(report, separators=(",", ":")))

    @asynccontextmanager
    async def reporting(self):
        stopped = asyncio.Event()

        async def heartbeat():
            while not stopped.is_set():
                try:
                    await asyncio.wait_for(stopped.wait(), timeout=_INTERVAL)
                except TimeoutError:
                    await self._emit("interval")

        await self._emit("start")
        task = asyncio.create_task(heartbeat())
        try:
            yield
        finally:
            stopped.set()
            await task
            await self._emit("stop")
