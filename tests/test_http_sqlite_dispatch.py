"""Exercise SQLite scheduling through HTTP with an isolated worker process."""
from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
import sys
from threading import Event

import pytest
from fastapi.testclient import TestClient

from cgimg import http_api, http_dispatch
from cgimg.http_capacity import RequestDeadlineExceeded
from cgimg.http_release import worker_options
from cgimg.http_sqlite_generation import (
    finish_generation, generation_status, pending_generations, record_generation_debit, record_submit_intent,
)
from cgimg.http_sqlite_ledger import LedgerBusy, LedgerUnavailable, SqliteLedger, initialize_isolated
from tests.test_http_api import HEADERS, IMAGE, KEY, post
from tests.test_http_dispatch import accounts, payload
from tests.test_http_sqlite_rollback import _publish_fixture_permit


@pytest.fixture
def guarded(tmp_path):
    isolated = initialize_isolated(tmp_path / "ledger", "dispatch-test")
    for row in accounts(2):
        isolated.insert_account(row)
    permit = tmp_path / "release" / "state.json"
    permit.parent.mkdir(mode=0o700)
    ledger = SqliteLedger.open_guarded(isolated.path.parent, isolated.identity, permit)
    ledger._write_gate.lock_path.touch(mode=0o600)
    ledger._write_gate.instance_path.touch(mode=0o600)
    _publish_fixture_permit(ledger._write_gate, "running", "dispatch-test")
    return ledger


_LOCAL_WORKER = """
import sys
from types import SimpleNamespace
from cgimg.http_sqlite_generation import GenerationAttempt, generation_status
from cgimg.http_sqlite_ledger import LedgerIdentity
from cgimg.http_sqlite_worker import SqliteTransportWork, open_sqlite_worker
from cgimg.http_upstream_transport import install_hooks

directory, ledger_id, batch_id, permit, deadline, outcome, *attempt_key = sys.argv[1:]
work = open_sqlite_worker(directory, LedgerIdentity(ledger_id, batch_id), permit,
                          GenerationAttempt(*attempt_key), deadline=float(deadline))
assert work.account['_cgimg_http_id'] == work.attempt.account_id
if outcome == 'crash-before-intent':
    sys.exit(8)

def local_request(*_args, **_kwargs):
    assert generation_status(work.ledger, work.attempt).submit_intent_at is not None
    if outcome == 'crash-after-intent':
        sys.exit(9)
    print('one external send')
    return SimpleNamespace(status_code=200, headers={})

token = work.account['access_token']
session = SimpleNamespace(request=local_request, headers={'authorization': f'Bearer {token}'})
backend = SimpleNamespace(session=session, access_token=token, _stream_picture_conversation=lambda *_: iter(()))
transport = SqliteTransportWork(work)
install_hooks(backend, transport, sqlite_worker=True)
backend.session.request('POST', 'https://chatgpt.com/backend-api/f/conversation')
transport.generated()
"""


@pytest.mark.parametrize("outcome", ["delivered", "crash-before-intent", "crash-after-intent"])
def test_http_dispatch_passes_one_persisted_attempt_to_a_local_worker(guarded, monkeypatch, outcome):
    attempts = []

    def run(attempt, request):
        assert request.n == 1
        assert pending_generations(guarded) == [attempt]
        assert generation_status(guarded, attempt).submit_intent_at is None
        child = subprocess.run([sys.executable, "-c", _LOCAL_WORKER, str(guarded.path.parent),
                                guarded.identity.ledger_id, guarded.identity.batch_id,
                                str(guarded._write_gate.path), str(request._deadline), outcome, *attempt._key()],
                               text=True, capture_output=True, timeout=4, **worker_options({}))
        assert child.stderr == ""
        if outcome == "crash-before-intent":
            assert child.returncode == 8 and child.stdout == ""
            assert finish_generation(guarded, attempt, "not_sent", worker_exited=True)
        elif outcome == "crash-after-intent":
            assert child.returncode == 9 and child.stdout == ""
            assert generation_status(guarded, attempt).submit_intent_at is not None
            assert not finish_generation(guarded, attempt, None, worker_exited=True)
        else:
            assert child.returncode == 0 and child.stdout.splitlines() == ["one external send"]
            assert generation_status(guarded, attempt).confirmed_debit_at is not None
            assert finish_generation(guarded, attempt, "used", worker_exited=True, delivered=True)
        attempts.append(attempt)
        return [IMAGE] if outcome == "delivered" else []

    dispatcher = http_dispatch.Dispatcher(sqlite_ledger=guarded, run_claimed=run)
    monkeypatch.setattr(http_api, "Dispatcher", lambda **_: dispatcher)
    app = http_api.create_app(KEY, release_gate=guarded._write_gate)
    with guarded._write_gate.instance(require_existing=True), TestClient(app) as client:
        response = post(client)
    attempt, = attempts
    status = generation_status(guarded, attempt)
    if outcome == "delivered":
        assert response.status_code == 200 and response.json()["data"] == [IMAGE]
        assert status.delivered and pending_generations(guarded) == []
    elif outcome == "crash-before-intent":
        assert response.status_code == 502
        assert status.outcome == "not_sent" and pending_generations(guarded) == []
    else:
        assert response.status_code == 502
        assert status.outcome is None and pending_generations(guarded) == [attempt]
    with guarded._transaction() as db:
        assert db.execute("SELECT count(*) FROM generation_attempts").fetchone() == (1,)


def test_candidate_io_does_not_block_release_of_another_slot(guarded, monkeypatch):
    running, finish, reading, resume = [Event() for _ in range(4)]
    select = http_dispatch.select_generation_candidates

    def select_paused(*args, **kwargs):
        if running.is_set():
            reading.set()
            assert resume.wait(4)
        return select(*args, **kwargs)

    def run(attempt, request):
        if request.prompt == "first":
            running.set()
            assert finish.wait(4)
        assert finish_generation(guarded, attempt, "not_sent", worker_exited=True)
        return []

    monkeypatch.setattr(http_dispatch, "select_generation_candidates", select_paused)
    dispatcher = http_dispatch.Dispatcher(max_concurrency=2, sqlite_ledger=guarded, run_claimed=run)
    try:
        with ThreadPoolExecutor(max_workers=2) as callers:
            first = callers.submit(dispatcher.generate, payload().model_copy(update={"prompt": "first"}))
            try:
                assert running.wait(2)
                second = callers.submit(dispatcher.generate, payload())
                assert reading.wait(2)
                finish.set()
                with pytest.raises(RuntimeError, match="No image worker succeeded"):
                    first.result(timeout=2)
                assert dispatcher.active_count == 0
            finally:
                finish.set()
                resume.set()
            with pytest.raises(RuntimeError, match="No image worker succeeded"):
                second.result(timeout=2)
    finally:
        dispatcher.close()


def test_full_sqlite_pool_skips_candidate_scan(guarded, monkeypatch):
    dispatcher = http_dispatch.Dispatcher(max_concurrency=1, sqlite_ledger=guarded, run_claimed=lambda *_: [])
    dispatcher._active["busy"] = http_dispatch.Reservation("busy", {"identity:busy"})
    monkeypatch.setattr(http_dispatch, "select_generation_candidates",
                        lambda *_args, **_kwargs: pytest.fail("full pool must not scan SQLite candidates"))
    request = payload()
    request._deadline = http_dispatch.time.monotonic() + 1
    try:
        with pytest.raises(http_dispatch.CapacityError) as error:
            dispatcher._reserve_with_wait(1, set(), request, {}, "initial_wait_ms", continuation=False)
        assert error.value.snapshot["reason"] == "worker_limit"
    finally:
        dispatcher._active.clear()
        dispatcher.close()


def test_deadline_after_claim_closes_unstarted_attempt(guarded, monkeypatch):
    claim = http_dispatch.claim_generation
    request = payload()
    claimed = []
    remaining = http_dispatch.remaining_time

    def expired_after_claim(payload):
        if claimed:
            raise RequestDeadlineExceeded("fixture deadline after commit")
        return remaining(payload)

    def capture(*args, **kwargs):
        attempt = claim(*args, **kwargs)
        assert attempt is not None
        claimed.append(attempt)
        return attempt

    monkeypatch.setattr(http_dispatch, "claim_generation", capture)
    monkeypatch.setattr(http_dispatch, "remaining_time", expired_after_claim)

    def unexpected_worker(*_):
        pytest.fail("worker launched after the request deadline")

    dispatcher = http_dispatch.Dispatcher(sqlite_ledger=guarded, run_claimed=unexpected_worker)
    try:
        with pytest.raises(RequestDeadlineExceeded, match="after commit"):
            dispatcher.generate(request)
        assert pending_generations(guarded) == []
        attempt, = claimed
        assert generation_status(guarded, attempt).outcome == "not_sent"
    finally:
        dispatcher.close()


@pytest.mark.parametrize(("stage", "failure", "http_status", "code"), [
    ("read", LedgerUnavailable, 503, "account_store_unavailable"),
    ("claim", LedgerUnavailable, 503, "account_store_unavailable"),
    ("claim", LedgerBusy, 429, "server_busy"),
])
def test_store_failures_keep_their_http_classification(guarded, monkeypatch, stage, failure, http_status, code):
    def fail(*_, **__):
        raise failure("synthetic private storage detail")

    def unexpected_worker(*_):
        pytest.fail("worker launched with a failed store operation")

    monkeypatch.setattr(http_dispatch, "claim_generation" if stage == "claim" else "select_generation_candidates", fail)
    dispatcher = http_dispatch.Dispatcher(sqlite_ledger=guarded, run_claimed=unexpected_worker)
    monkeypatch.setattr(http_api, "Dispatcher", lambda **_: dispatcher)
    with TestClient(http_api.create_app(KEY)) as client:
        response = post(client)
        assert response.status_code == http_status
        assert response.json()["error"]["code"] == code
        assert "private storage detail" not in response.text
    assert dispatcher.active_count == 0 and not pending_generations(guarded)


def test_busy_claim_cannot_make_submitted_sibling_retryable(guarded, monkeypatch):
    claim = http_dispatch.claim_generation

    def claim_one(ledger, account_id, *args, **kwargs):
        if account_id == "1":
            raise LedgerBusy()
        return claim(ledger, account_id, *args, **kwargs)

    def run(attempt, _request):
        assert record_submit_intent(guarded, attempt)
        raise RuntimeError("unconfirmed result")

    monkeypatch.setattr(http_dispatch, "claim_generation", claim_one)
    dispatcher = http_dispatch.Dispatcher(sqlite_ledger=guarded, run_claimed=run)
    monkeypatch.setattr(http_api, "Dispatcher", lambda **_: dispatcher)
    with TestClient(http_api.create_app(KEY)) as client:
        response = client.post("/v2/images/generations", headers=HEADERS, json={"prompt": "fixture", "n": 2})
    assert response.status_code == 503 and "Retry-After" not in response.headers
    attempt, = pending_generations(guarded)
    assert generation_status(guarded, attempt).submit_intent_at is not None


def test_batch_preserves_delivery_when_sibling_claim_fails(guarded, monkeypatch, tmp_path):
    claim = http_dispatch.claim_generation

    def claim_one(ledger, account_id, *args, **kwargs):
        if account_id == "1":
            raise LedgerUnavailable("sensitive fixture error")
        return claim(ledger, account_id, *args, **kwargs)

    def run(attempt, _request):
        assert attempt.account_id == "0"
        assert record_submit_intent(guarded, attempt)
        assert record_generation_debit(guarded, attempt)
        assert finish_generation(guarded, attempt, "used", worker_exited=True, delivered=True)
        return [IMAGE]

    monkeypatch.setattr(http_dispatch, "claim_generation", claim_one)
    event_directory = tmp_path / "events"
    monkeypatch.setenv("CGIMG_IMAGE_EVENT_LOG_DIR", str(event_directory))
    dispatcher = http_dispatch.Dispatcher(sqlite_ledger=guarded, run_claimed=run)
    monkeypatch.setattr(http_api, "Dispatcher", lambda **_: dispatcher)
    with TestClient(http_api.create_app(KEY)) as client:
        response = client.post("/v2/images/generations", headers=HEADERS, json={"prompt": "fixture", "n": 2})
    assert response.status_code == 200
    assert response.json()["data"] == [IMAGE]
    assert response.json()["summary"] == {"outcome": "partial", "requested_images": 2, "response_images": 1,
                                          "reason": "processing_failed"}
    rows = [json.loads(line) for line in (event_directory / "events.jsonl").read_text().splitlines()]
    assert any(row.get("stop_reason") == "account_store_unavailable" for row in rows)
    assert "sensitive fixture error" not in repr(rows)
    assert dispatcher.active_count == 0 and not pending_generations(guarded)
