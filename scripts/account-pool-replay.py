"""Replay synthetic overlapping image edits through the HTTP service and SQLite ledger."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
import base64
import json
import logging
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import time
from unittest.mock import patch

from fastapi.testclient import TestClient

from cgimg import http_dispatch
from cgimg.http_api import create_app
from cgimg.http_image_trace import REQUEST_ID_HEADER
from cgimg.http_sqlite_generation import (
    finish_generation, pending_generations, record_generation_debit, record_submit_intent,
)
from cgimg.http_sqlite_ledger import SqliteLedger, initialize_isolated
from tests.test_http_dispatch import accounts
from tests.test_http_edits import HEADERS, KEY, picture, post
from tests.test_http_sqlite_rollback import _publish_fixture_permit


# Copied from the synthetic JSON/SQLite prototype. Historical request-level timings are unavailable.
TIMINGS = [(190, 0), (205, 5), (220, 10), (235, 15), (250, 20)]
BACKGROUND, FOREGROUND = "background-claim", "overlapping-edit"
PARTIAL, DEADLINE = "fault-partial", "fault-deadline"
TIMEOUT = 6
REQUEST_IDS = {label: f"00000000-0000-4000-8000-{index:012d}" for index, label in
               enumerate((BACKGROUND, FOREGROUND, "fault-initial", PARTIAL, DEADLINE))}


def open_fixture(directory):
    isolated = initialize_isolated(directory / "ledger", "replay")
    for account in accounts(12):
        isolated.insert_account(account)
    release = directory / "release"
    release.mkdir(mode=0o700)
    ledger = SqliteLedger.open_guarded(isolated.path.parent, isolated.identity, release / "permit.json")
    gate = ledger._write_gate
    gate.lock_path.touch(mode=0o600)
    gate.instance_path.touch(mode=0o600)
    _publish_fixture_permit(gate, "running", "replay")
    return ledger


def block_writer(path, locked, release, wait_for=None):
    if wait_for is not None and not wait_for.wait(TIMEOUT):
        raise RuntimeError("first synthetic edit did not settle")
    with closing(sqlite3.connect(path, timeout=0)) as db:
        db.execute("BEGIN IMMEDIATE")
        locked.set()
        if not release.wait(TIMEOUT):
            raise RuntimeError("synthetic writer was not released")
        db.rollback()


def request(client, raw, label, count=1):
    return post(client, images=[("image", ("fixture.png", raw, "image/png"))],
                fields={"prompt": label, "n": count},
                headers={**HEADERS, REQUEST_ID_HEADER: REQUEST_IDS[label]})


def result(response, admission, label):
    body = response.json()
    return {"status": response.status_code, "images": len(body.get("data", [])),
            "reason": admission[REQUEST_IDS[label]].get("stop_reason"), "error": body.get("error", {}).get("code")}


def record(counts, receipt):
    counts["http_200"] += receipt["status"] == 200
    counts["http_429"] += receipt["status"] == 429
    counts["storage_429"] += receipt["status"] == 429 and receipt["reason"] == "pool_lock_busy"
    counts["images"] += receipt["images"]
    counts["partial"] += 0 < receipt["images"] < 1  # The paired requests each ask for one image.


def replay(ledger, repeats):
    raw = picture()
    image = {"b64_json": base64.b64encode(raw).decode("ascii")}
    started_claim, settled, writer_locked = Event(), Event(), Event()
    durations, admission, entries = {}, {}, Counter()
    observed_claim = http_dispatch.Dispatcher._execute_sqlite
    post_deadline = 0

    def measure_claim(dispatcher, reservation, payload):
        if payload.prompt == BACKGROUND:
            durations["started"] = time.monotonic()
            started_claim.set()
        return observed_claim(dispatcher, reservation, payload)

    def run(local_ledger, attempt, payload):
        nonlocal post_deadline
        now = time.monotonic()
        if now >= payload._deadline:
            post_deadline += 1
        if payload.prompt == FOREGROUND:
            durations["foreground_entry"] = now
        entries[payload.prompt] += 1
        assert record_submit_intent(local_ledger, attempt)
        if payload.prompt == BACKGROUND:
            # Simulate the slow work with the lease held and the write transaction closed.
            time.sleep(max(0, durations["started"] + durations["hold_ms"] / 1000 - time.monotonic()))
        assert record_generation_debit(local_ledger, attempt)
        assert finish_generation(local_ledger, attempt, "used", worker_exited=True, delivered=True)
        if payload.prompt == PARTIAL:
            settled.set()
            assert writer_locked.wait(TIMEOUT)
        if payload.prompt == DEADLINE:
            time.sleep(max(0, payload._deadline - time.monotonic()) + 0.005)
        return [image]

    def sample_admission(row, correlation, **_):
        if row["event"] == "image_request_admission":
            admission[correlation] = row

    cases, background_counts = [], Counter()
    app_factory = partial(create_app, KEY, max_concurrency=4, batch_concurrency=1, sqlite_writer=ledger)
    with (patch.object(http_dispatch, "run_sqlite_generation", run),
          patch.object(http_dispatch.Dispatcher, "_execute_sqlite", measure_claim),
          patch.object(http_dispatch, "log_admission", sample_admission),
          TestClient(app_factory()) as client, ThreadPoolExecutor(max_workers=1) as pool):
        for hold_ms, arrival_ms in TIMINGS:
            counts = Counter()
            for _ in range(repeats):
                started_claim.clear()
                admission.clear()
                durations["hold_ms"] = hold_ms
                durations["foreground_entry"] = float("inf")
                background = pool.submit(request, client, raw, BACKGROUND)
                assert started_claim.wait(TIMEOUT)
                time.sleep(max(0, durations["started"] + arrival_ms / 1000 - time.monotonic()))
                foreground = request(client, raw, FOREGROUND)
                record(counts, result(foreground, admission, FOREGROUND))
                counts["overlaps"] += durations["foreground_entry"] < durations["started"] + hold_ms / 1000
                record(background_counts, result(background.result(TIMEOUT), admission, BACKGROUND))
            cases.append({"hold_ms": hold_ms, "arrival_offset_ms": arrival_ms, "requests": repeats, **counts})

        faults = {}
        for label, count in (("fault-initial", 1), (PARTIAL, 2)):
            admission.clear()
            writer_locked.clear()
            release = Event()
            writer = pool.submit(block_writer, ledger.path, writer_locked, release, settled if count == 2 else None)
            try:
                if count == 1:
                    assert writer_locked.wait(TIMEOUT)
                started = time.monotonic()
                response = request(client, raw, label, count)
                faults[label] = {**result(response, admission, label),
                                 "duration_ms": round((time.monotonic() - started) * 1000, 2)}
            finally:
                release.set()
                writer.result(TIMEOUT)
        with patch.dict(os.environ, {"CGIMG_TASK_TIMEOUT": "1"}):
            faults[DEADLINE] = result(request(client, raw, DEADLINE, 2), admission, DEADLINE)

    pending = len(pending_generations(ledger))
    passed = (all(row["http_200"] == row["images"] == row["overlaps"] == repeats for row in cases)
              and background_counts["http_200"] == background_counts["images"] == repeats * len(TIMINGS)
              and faults["fault-initial"]["status"] == 429 and faults["fault-initial"]["reason"] == "pool_lock_busy"
              and faults[PARTIAL]["status"] == 200 and faults[PARTIAL]["images"] == 1
              and faults[PARTIAL]["reason"] == "pool_lock_busy"
              and faults[DEADLINE] == {"status": 200, "images": 1, "reason": "request_deadline", "error": None}
              and entries[PARTIAL] == entries[DEADLINE] == 1 and post_deadline == pending == 0)
    return {"fixture": "synthetic", "sqlite_version": sqlite3.sqlite_version, "passed": passed,
            "cases": cases, "background": dict(background_counts), "worker_entries": dict(entries),
            "worker_entries_after_deadline": post_deadline, "pending_generations": pending, "faults": faults}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, choices=range(1, 101), metavar="1..100", default=100)
    args = parser.parse_args()
    started = time.monotonic()
    logging.getLogger("cgimg.http_capacity").setLevel(logging.CRITICAL)
    with TemporaryDirectory(prefix="cgimg-pool-replay-") as temp, patch.dict(
            os.environ, {"CGIMG_IMAGE_EVENT_LOG_DIR": str(Path(temp) / "events"), "CGIMG_TASK_TIMEOUT": "4"}):
        receipt = replay(open_fixture(Path(temp)), args.repeats)
    print(json.dumps({**receipt, "duration_seconds": round(time.monotonic() - started, 2)}, indent=2))
    raise SystemExit(not receipt["passed"])
