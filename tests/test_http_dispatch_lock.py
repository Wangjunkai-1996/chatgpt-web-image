"""Use the real dispatch snapshot and a separate local process holding its lock."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from datetime import datetime
import errno
import json
import select
import subprocess
import sys
import time
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from cgimg import http_accounts, http_api, http_dispatch
from cgimg.http_error_report import report
from tests.test_http_admission_stop import admission
from tests.test_http_api import HEADERS, KEY, post
from tests.test_http_dispatch import BlockingRunner, accounts, image


_HOLDER = """
import fcntl, select, sys
with open(sys.argv[1], "a") as handle:
    fcntl.flock(handle, fcntl.LOCK_EX)
    print("locked", flush=True)
    if not select.select([sys.stdin], [], [], 8)[0]:
        sys.exit(1)
    sys.stdin.read()
"""


@contextmanager
def hold_lock(tmp_path):
    child = subprocess.Popen([sys.executable, "-I", "-S", "-c", _HOLDER, str(tmp_path / "auth.lock")],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert select.select([child.stdout], [], [], 2)[0] and child.stdout.readline() == b"locked\n"
        yield
    finally:
        child.stdin.close()
        child.stdout.close()
        try:
            assert child.wait(timeout=2) == 0
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=2)
            raise


@pytest.fixture
def service(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path))
    monkeypatch.setenv("CGIMG_IMAGE_EVENT_LOG_DIR", str(tmp_path / "events"))
    monkeypatch.setenv("CGIMG_TASK_TIMEOUT", "10")
    http_accounts._save_all(accounts(2))
    caplog.set_level("INFO", logger="uvicorn.error")
    runner = BlockingRunner(1)
    dispatcher = http_dispatch.Dispatcher(2, run_image=runner, batch_concurrency=1, admission_wait_secs=0)
    monkeypatch.setattr(http_api, "Dispatcher", lambda **kwargs: dispatcher)
    app = http_api.create_app(KEY, max_concurrency=2, batch_concurrency=1)
    with TestClient(app) as client, ThreadPoolExecutor(4) as pool:
        try:
            yield client, pool, dispatcher, runner
        finally:
            runner.release.set()


def assert_ready(client, pool, requests, images):
    response = pool.submit(client.get, "/readyz", headers=HEADERS).result(timeout=1)
    assert response.status_code == 200
    status = response.json()
    assert status["active_image_requests"] == requests
    assert status["active_images"] == images
    assert status["waiting_image_requests"] == 0


def test_external_lock_allows_ready_and_completion_then_retries_without_notification(
        service, tmp_path, monkeypatch, caplog):
    client, pool, dispatcher, runner = service
    monkeypatch.setattr(http_dispatch, "_LOCK_WAIT_SECS", 5, raising=False)
    first = pool.submit(post, client)
    assert runner.entered.wait(2)
    with hold_lock(tmp_path):
        second = pool.submit(post, client)
        deadline = time.monotonic() + 2
        while not dispatcher._storage_waiters:
            assert not second.done() and time.monotonic() < deadline
            time.sleep(0.005)
        assert_ready(client, pool, 2, 1)
        runner.release.set()
        assert first.result(timeout=1).status_code == 200
        assert_ready(client, pool, 1, 0)
        assert not second.done() and len(runner.calls) == 1
        caplog.clear()
    assert second.result(timeout=2).status_code == 200
    assert len(runner.calls) == 2 and dispatcher._storage_waiters == 0
    assert_ready(client, pool, 0, 0)
    event = admission(caplog)
    assert event["pool_lock_wait_ms"] > 0
    assert event["initial_wait_ms"] == event["continuation_wait_ms"] == 0


def test_competing_waiters_recheck_the_last_slot(service, tmp_path, monkeypatch):
    client, pool, dispatcher, runner = service
    monkeypatch.setattr(http_dispatch, "_LOCK_WAIT_SECS", 5)
    first = pool.submit(post, client)
    assert runner.entered.wait(2)
    with hold_lock(tmp_path):
        requests = [pool.submit(post, client) for _ in range(2)]
        deadline = time.monotonic() + 2
        while dispatcher._storage_waiters != 2:
            assert not any(request.done() for request in requests)
            assert time.monotonic() < deadline
            time.sleep(0.005)
        assert_ready(client, pool, 3, 1)
        assert pool.submit(post, client).result(timeout=1).status_code == 429
    done, pending = wait(requests, timeout=2, return_when=FIRST_COMPLETED)
    assert len(done) == len(pending) == 1
    assert done.pop().result().status_code == 429
    assert_ready(client, pool, 2, 2)
    runner.release.set()
    assert first.result(timeout=2).status_code == pending.pop().result(timeout=2).status_code == 200
    assert len(set(runner.calls)) == 2 and not dispatcher._storage_waiters
    assert_ready(client, pool, 0, 0)


@pytest.mark.parametrize("scenario", ["initial", "partial", "deadline"])
def test_file_lock_budget_without_capacity_queue(service, tmp_path, monkeypatch, caplog, scenario):
    client, pool, dispatcher, runner = service
    monkeypatch.setattr(http_dispatch, "_LOCK_WAIT_SECS", 2 if scenario == "deadline" else 0.06, raising=False)
    if scenario == "deadline":
        def shorten(payload):
            payload._deadline = time.monotonic() + 0.06
            return dispatcher.generate(payload)

        client.app.state.generate = shorten
    if scenario == "partial":
        request = pool.submit(post, client, n=2)
        assert runner.entered.wait(2)
    with hold_lock(tmp_path):
        runner.release.set()
        if scenario != "partial":
            request = pool.submit(post, client)
        response = request.result(timeout=1)
    assert dispatcher._storage_waiters == 0
    assert_ready(client, pool, 0, 0)
    if scenario == "partial":
        assert len(runner.calls) == 1
        assert response.status_code == 200 and response.json()["data"] == image(runner.calls[0])
    else:
        assert not runner.calls and not dispatcher._last_used
        if scenario == "initial":
            assert response.status_code == 429 and response.headers["Retry-After"] == "10"
            assert response.json()["error"]["code"] == "server_busy"
        else:
            assert response.status_code == 504
            assert response.json()["error"]["code"] == "image_request_timeout"
    event = admission(caplog)
    assert event["stop_reason"] == ("request_deadline" if scenario == "deadline" else "pool_lock_busy")
    assert event["initial_wait_ms"] == event["continuation_wait_ms"] == 0
    assert event["pool_lock_wait_ms"] > 0
    rows = [json.loads(line) for line in (tmp_path / "events/errors.jsonl").read_text().splitlines()]
    archived, = [row for row in rows if row["event"] == "image_request_admission"]
    assert archived["stop_reason"] == event["stop_reason"]
    assert archived["pool_lock_wait_ms"] == event["pool_lock_wait_ms"]
    result, = [row for row in rows if row["event"] == "image_request_result"]
    assert result["case_id"] == archived["case_id"]
    if scenario != "deadline":
        assert archived["pool_lock_stop"] == "budget_elapsed"
        case = report(tmp_path / "events", case_id=archived["case_id"])["diagnosis"]
        assert case["reason"] == "pool_lock_busy"
        assert "调度存储锁繁忙" in case["conclusion"]
        first_busy = case["dispatch"]["pool_lock_first_busy_at"]
        last_busy = case["dispatch"]["pool_lock_last_busy_at"]
        assert first_busy <= last_busy <= archived["at"]
        assert datetime.fromisoformat(first_busy).utcoffset().total_seconds() == 0
    if scenario == "initial":
        rejected, = [row for row in rows if row["event"] == "image_admission_rejected"]
        assert rejected["reason"] == "pool_lock_busy"
        assert rejected["pool_lock_stop"] == "budget_elapsed"


@pytest.mark.parametrize("stage", ["lock", "read"])
def test_other_io_errors_do_not_retry_or_claim_storage_waiter(service, monkeypatch, caplog, stage):
    client, pool, dispatcher, runner = service
    runner.release.set()
    if stage == "lock":
        operation = Mock(side_effect=OSError(errno.EIO, "synthetic lock failure"))
        monkeypatch.setattr(http_accounts.fcntl, "flock", operation)
    else:
        operation = Mock(side_effect=BlockingIOError(errno.EAGAIN, "synthetic read failure"))
        monkeypatch.setattr(http_accounts, "_read_all", operation)
    response = pool.submit(post, client).result(timeout=1)
    assert response.status_code == 502 and response.json()["error"]["code"] == "image_generation_failed"
    operation.assert_called_once()
    assert not runner.calls and not dispatcher._storage_waiters
    assert admission(caplog)["stop_reason"] == "reservation_failed"
