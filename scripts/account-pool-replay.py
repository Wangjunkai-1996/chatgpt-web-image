"""Replay synthetic overlapping image edits through the HTTP service and SQLite ledger."""
import argparse
import base64
from collections import Counter
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import time
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from cgimg import http_dispatch
from cgimg.http_api import create_app
from cgimg.http_image_trace import REQUEST_ID_HEADER
from cgimg.http_sqlite_generation import generation_status, pending_generations, record_generation_debit, record_submit_intent
from cgimg.http_sqlite_ledger import SqliteLedger, initialize_isolated
from tests.test_http_dispatch import accounts
from tests.test_http_edits import HEADERS, KEY, picture, post
from tests.test_http_sqlite_rollback import _publish_fixture_permit

# Synthetic timings from the prototype. Historical request-level timings are unavailable.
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
    assert wait_for is None or wait_for.wait(TIMEOUT), "first synthetic edit did not settle"
    with closing(sqlite3.connect(path, timeout=0)) as db:
        db.execute("BEGIN IMMEDIATE")
        locked.set()
        assert release.wait(TIMEOUT), "synthetic writer was not released"


def request(client, raw, label, count=1):
    return post(client, images=[("image", ("fixture.png", raw, "image/png"))],
                fields={"prompt": label, "n": count},
                headers={**HEADERS, REQUEST_ID_HEADER: REQUEST_IDS[label]})


def replay(ledger, repeats):
    raw = picture()
    image = {"b64_json": base64.b64encode(raw).decode("ascii")}
    started_claim, settled, writer_locked = Event(), Event(), Event()
    durations, admission, entries = {}, {}, Counter()
    worker_failures, failed_samples = [], []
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
        phase, completed = "submit_intent", False
        try:
            assert record_submit_intent(local_ledger, attempt)
            if payload.prompt == BACKGROUND:
                # Leave the lease held and close the database transaction during slow work.
                time.sleep(max(0, durations["started"] + durations["hold_ms"] / 1000 - time.monotonic()))
            phase = "confirm_debit"
            assert record_generation_debit(local_ledger, attempt)
            completed = True
        except Exception as exc:
            worker_failures.append({"request": payload.prompt, "phase": phase, "error": type(exc).__name__})
            raise
        finally:
            try:
                http_dispatch._finish_sqlite(local_ledger, attempt, SimpleNamespace(),
                                             None if completed else "worker_failed", int(not completed))
            except Exception as exc:
                worker_failures.append({"request": payload.prompt, "phase": "settlement", "error": type(exc).__name__})
                raise
        if payload.prompt == PARTIAL:
            settled.set()
            assert writer_locked.wait(TIMEOUT)
        if payload.prompt == DEADLINE:
            time.sleep(max(0, payload._deadline - time.monotonic()) + 0.005)
        return [image]

    def sample_admission(row, correlation, **_):
        if row["event"] == "image_request_admission":
            admission[correlation] = row

    def result(response, label):
        body = response.json()
        reason = admission.get(REQUEST_IDS[label], {}).get("stop_reason")
        return {"status": response.status_code, "images": len(body.get("data", [])),
                "reason": reason, "error": body.get("error", {}).get("code")}

    cases, background_counts = [], Counter()
    with (patch.object(http_dispatch, "run_sqlite_generation", run),
          patch.object(http_dispatch.Dispatcher, "_execute_sqlite", measure_claim),
          patch.object(http_dispatch, "log_admission", sample_admission),
          TestClient(create_app(KEY, max_concurrency=4, batch_concurrency=1, sqlite_writer=ledger)) as client,
          ThreadPoolExecutor(max_workers=1) as pool):
        for hold_ms, arrival_ms in TIMINGS:
            counts = Counter()
            for sample in range(1, repeats + 1):
                started_claim.clear()
                admission.clear()
                durations["hold_ms"] = hold_ms
                durations["foreground_entry"] = float("inf")
                background = pool.submit(request, client, raw, BACKGROUND)
                assert started_claim.wait(TIMEOUT)
                time.sleep(max(0, durations["started"] + arrival_ms / 1000 - time.monotonic()))
                foreground = request(client, raw, FOREGROUND)
                edit = result(foreground, FOREGROUND)
                overlap = durations["foreground_entry"] < durations["started"] + hold_ms / 1000
                other = result(background.result(TIMEOUT), BACKGROUND)
                for totals, receipt in ((counts, edit), (background_counts, other)):
                    totals[f"http_{receipt['status']}"] += 1
                    totals["storage_429"] += receipt["status"] == 429 and receipt["reason"] == "pool_lock_busy"
                    totals["images"] += receipt["images"]
                counts["overlaps"] += overlap
                if any((row["status"], row["images"]) != (200, 1) for row in (edit, other)) or not overlap or worker_failures:
                    failed_samples.append({"hold_ms": hold_ms, "sample": sample, "foreground": edit,
                                           "background": other, "overlap": overlap, "worker_failures": worker_failures[:]})
                    worker_failures.clear()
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
                faults[label] = {**result(response, label),
                                 "duration_ms": round((time.monotonic() - started) * 1000, 2)}
            finally:
                release.set()
                writer.result(TIMEOUT)
        with patch.dict(os.environ, {"CGIMG_TASK_TIMEOUT": "1"}):
            faults[DEADLINE] = result(request(client, raw, DEADLINE, 2), DEADLINE)

    pending = []
    for attempt in pending_generations(ledger):
        status = generation_status(ledger, attempt)
        pending.append({"submit_intent": status.submit_intent_at is not None,
                        "debit": status.confirmed_debit_at is not None})
    passed = (not failed_samples and not worker_failures
              and faults["fault-initial"]["status"] == 429 and faults["fault-initial"]["reason"] == "pool_lock_busy"
              and faults[PARTIAL]["status"] == 200 and faults[PARTIAL]["images"] == 1
              and faults[PARTIAL]["reason"] == "pool_lock_busy"
              and faults[DEADLINE] == {"status": 200, "images": 1, "reason": "request_deadline", "error": None}
              and entries[PARTIAL] == entries[DEADLINE] == 1 and post_deadline == 0 and not pending)
    return {"fixture": "synthetic", "sqlite_version": sqlite3.sqlite_version, "passed": passed,
            "cases": cases, "background": dict(background_counts), "worker_entries": dict(entries),
            "worker_entries_after_deadline": post_deadline, "pending_generations": len(pending), "faults": faults,
            "pending_evidence": pending, "failed_samples": failed_samples, "fault_worker_failures": worker_failures}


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
