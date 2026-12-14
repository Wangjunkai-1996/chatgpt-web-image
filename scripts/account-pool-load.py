"""Compare managed JSON and SQLite at the same synthetic peak and double that rate.

Local: uv run --frozen --no-sync python scripts/account-pool-load.py --scale 1
Exact image example (replace IMAGE with the already loaded candidate):
  docker run --rm --pull never --network none -v "$PWD/scripts:/bench:ro" \
    --entrypoint /app/.venv/bin/python IMAGE /bench/account-pool-load.py --scale 1
"""
import argparse
import asyncio
import base64
from collections import Counter, defaultdict
from contextlib import closing
from io import BytesIO
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from httpx import ASGITransport, AsyncClient
from PIL import Image

from cgimg import http_accounts, http_capacity, http_dispatch, http_managed, http_managed_usage
from cgimg.http_api import create_app
from cgimg.http_image_trace import REQUEST_ID_HEADER
from cgimg.http_leases import LEASE_FIELD
from cgimg.http_release import STATE_ENV
from cgimg.http_sqlite_generation import (
    generation_status, pending_generations, record_generation_debit, record_submit_intent,
)
from cgimg.http_sqlite_ledger import LedgerBusy
from account_pool_load_fixture import ACCOUNTS, fixture, schedule, seed_accounts


KEY = "offline-synthetic-account-pool-key"
WORK_MS = 12


def percentiles(samples):
    ordered = sorted(samples)
    return {"count": len(ordered), **{
        name: round(ordered[math.ceil(len(ordered) * q) - 1], 3) if ordered else None
        for name, q in (("p95", 0.95), ("p99", 0.99), ("max", 1))
    }}


async def load(directory, backend, rows, png, arrivals):
    ledger, gate = fixture(directory, backend, rows)
    timings, claims, admission, counts = defaultdict(list), Counter(), {}, Counter()
    image = [{"b64_json": base64.b64encode(png).decode("ascii")}]

    def measure(operation, action):
        def timed(*args, **kwargs):
            started = time.monotonic_ns()
            outcome = "raised"
            try:
                value = action(*args, **kwargs)
                outcome = "success" if value else "declined"
                return value
            except LedgerBusy:
                outcome = "busy"
                raise
            finally:
                timings[f"{operation}_ms"].append((time.monotonic_ns() - started) / 1_000_000)
                claims[f"{operation}_{outcome}"] += 1
        return timed

    def simulated_image(payload):
        if time.monotonic() >= payload._deadline:
            counts["worker_started_after_deadline"] += 1
        time.sleep(WORK_MS / 1000)

    def run_json(work, payload, _timeout):
        http_managed.mark_submit(work)
        simulated_image(payload)
        http_managed.generated(work)
        http_managed_usage.finish(work)
        return image

    submit = measure("submit", record_submit_intent)
    debit = measure("debit", record_generation_debit)
    finish = measure("settle", http_dispatch.finish_generation)

    def run_sqlite(local, attempt, payload):
        failure = "worker_failed"
        try:
            assert submit(local, attempt)
            simulated_image(payload)
            assert debit(local, attempt)
            failure = None
            return image
        finally:
            http_dispatch._finish_sqlite(local, attempt, SimpleNamespace(), failure, int(failure is not None))

    def capture(row, correlation, **_):
        if reason := row.get("stop_reason", row.get("reason")):
            admission[correlation] = reason

    async def send(client, start, sequence, offset, route, n):
        due = start + offset
        await asyncio.sleep(max(0, due - time.monotonic()))
        started = time.monotonic()
        timings["arrival_delay_ms"].append((started - due) * 1000)
        if route == "readyz":
            response = await client.get("/readyz")
            timings["readiness_ms"].append((time.monotonic() - started) * 1000)
            counts[f"readiness_http_{response.status_code}"] += 1
            return
        correlation = str(UUID(int=sequence + 1))
        path, headers = f"/v1/images/{route}", {REQUEST_ID_HEADER: correlation}
        if route == "edits":
            response = await client.post(path, headers=headers, data={"prompt": "fixture", "n": n},
                                         files={"image": ("fixture.png", png, "image/png")})
        else:
            response = await client.post(path, headers=headers, json={"prompt": "fixture", "n": n})
        timings["single_image_ms" if n == 1 else "multi_image_ms"].append((time.monotonic() - started) * 1000)
        returned = len(response.json().get("data", []))
        counts[f"http_{response.status_code}"] += 1
        counts["images_requested"] += n
        counts["images_returned"] += returned
        counts["complete"] += returned == n
        counts["partial"] += 0 < returned < n
        if reason := admission.pop(correlation, None):
            counts[f"stop_{reason}"] += 1
        if response.status_code == 429:
            counts[f"429_{reason or 'unclassified'}"] += 1

    options = {"sqlite_writer": ledger} if ledger else {"release_gate": gate}
    with (patch.object(http_managed, "claim_generation", measure("claim", http_managed.claim_generation)),
          patch.object(http_dispatch, "claim_generation", measure("claim", http_dispatch.claim_generation)),
          patch.object(http_dispatch, "finish_generation", finish),
          patch.object(http_dispatch, "run_managed", run_json),
          patch.object(http_dispatch, "run_sqlite_generation", run_sqlite),
          patch.object(http_capacity, "log_admission", capture),
          patch.object(http_dispatch, "log_admission", capture)):
        app = create_app(KEY, max_concurrency=4, batch_concurrency=1, admission_wait_secs=60, **options)
        async with (app.router.lifespan_context(app), AsyncClient(transport=ASGITransport(app=app),
                    base_url="http://offline.test", headers={"Authorization": f"Bearer {KEY}"}) as client):
            start = time.monotonic()
            await asyncio.gather(*(send(client, start, seq, *arrival) for seq, arrival in enumerate(arrivals)))
    if ledger:
        pending = Counter()
        for attempt in pending_generations(ledger):
            status = generation_status(ledger, attempt)
            kind = "debit_confirmed" if status.confirmed_debit_at is not None else (
                "submission_uncertain" if status.submit_intent_at is not None else "unsubmitted")
            pending[kind] += 1
    else:
        pending = Counter("submission_uncertain" if row[LEASE_FIELD]["possibly_submitted"] else "unsubmitted"
                          for row in http_accounts._read_all() if LEASE_FIELD in row)
    return {"backend": backend, "requests": sum(route != "readyz" for _, route, _ in arrivals),
            "storage_outcomes": dict(claims), "counts": dict(counts), "pending_by_evidence": dict(pending),
            **{metric: percentiles(samples) for metric, samples in timings.items()}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("sustained", "burst"), default="burst")
    parser.add_argument("--backend", choices=("json", "sqlite", "both"), default="both")
    parser.add_argument("--scale", choices=("1", "2", "both"), default="both")
    parser.add_argument("--groups", type=int, choices=range(1, 101), metavar="1..100", default=1)
    parser.add_argument("--period-ms", type=int, default=240, choices=range(20, 1001), metavar="20..1000")
    args = parser.parse_args()
    start = time.monotonic()
    encoded = BytesIO()
    Image.new("RGB", (4, 4), "red").save(encoded, format="PNG")
    results = []
    with TemporaryDirectory(prefix="cgimg-pool-load-") as temp, closing(sqlite3.connect(":memory:")) as db:
        sqlite_version, source_id = db.execute("SELECT sqlite_version(), sqlite_source_id()").fetchone()
        root = Path(temp)
        environment = {"CGIMG_HTTP_ACCOUNT_BACKEND": "json", "CGIMG_HTTP_ACCOUNT_DIR": str(root / "seed"),
                       "CGIMG_TASK_TIMEOUT": "570", "CGIMG_IMAGE_EVENT_LOG_DIR": str(root / "events")}
        with patch.dict(os.environ, environment):
            os.environ.pop(STATE_ENV, None)
            rows = seed_accounts(http_managed.timestamp(time.time() + 3600))
        for multiplier in ((1, 2) if args.scale == "both" else (int(args.scale),)):
            label = f"{args.profile}_{multiplier}x"
            arrivals = schedule(args.groups, args.period_ms, multiplier, args.profile)
            for backend in (("json", "sqlite") if args.backend == "both" else (args.backend,)):
                directory = root / f"{label}-{backend}"
                with patch.dict(os.environ, {**environment, "CGIMG_HTTP_ACCOUNT_DIR": str(directory / "json"),
                                             "CGIMG_IMAGE_EVENT_LOG_DIR": str(directory / "events")}):
                    os.environ.pop(STATE_ENV, None)
                    async def bounded():
                        async with asyncio.timeout(110):
                            return await load(directory, backend, rows, encoded.getvalue(), arrivals)
                    results.append({"profile": label, "last_arrival_s": max(row[0] for row in arrivals),
                                    **asyncio.run(bounded())})
                    print(f"{label} {backend} completed", file=sys.stderr)
    print(json.dumps({"fixture": "synthetic", "accounts": ACCOUNTS, "worker_ms": WORK_MS,
                      "source_revision": os.getenv("CGIMG_SOURCE_REVISION"),
                      "sqlite_version": sqlite_version, "sqlite_source_id": source_id,
                      "duration_seconds": round(time.monotonic() - start, 3), "results": results}, indent=2))
