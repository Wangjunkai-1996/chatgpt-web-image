"""Verify private admission evidence at the HTTP boundary without calling upstream."""
from concurrent.futures import ThreadPoolExecutor
import json
import select
import subprocess
import sys
import threading
import time
from uuid import uuid4

import anyio
import pytest
from fastapi.testclient import TestClient

from cgimg import http_accounts, http_api, http_dispatch, http_managed, http_managed_usage
from cgimg.http_account_proof import Proof
from cgimg.http_dispatch import Dispatcher
from cgimg.http_image_trace import REQUEST_ID_HEADER


KEY = "test-api-key-for-private-capacity"
HEADERS = {"Authorization": f"Bearer {KEY}"}
RID = "52ea5dea-a5c6-11ef-9ab2-325096b39f47"


def test_http_busy_snapshot_explains_filtered_rows_without_disclosing_accounts(caplog):
    now = time.time()
    held = {"purpose": "generate", "expires": now + 600, "id": "secret-lease", "possibly_submitted": True}
    rows = [{"_cgimg_http_id": f"private-{i}", "access_token": f"secret-token-{i}",
             "_cgimg_managed": {"quota_remaining": 2}} for i in range(7)]
    rows[0]["_cgimg_http_lease"] = held
    rows[1]["access_token"] = rows[0]["access_token"]  # Alias of the held account.
    rows[2]["_cgimg_http_lease"] = {**held, "purpose": "maintain"}
    rows[3]["_cgimg_http_lease"] = {**held, "usage_pending": True}
    rows[4]["refresh_error_at"] = now
    rows[5].update(restore_at=now + 600, _cgimg_managed={"quota_remaining": 0})
    rows[6]["_cgimg_http_lease"] = "corrupt"
    dispatcher = Dispatcher(load_accounts=lambda: rows)
    app = http_api.create_app(KEY)
    app.state.accounts = lambda: rows
    app.state.generate = dispatcher.generate
    try:
        with TestClient(app) as client:
            response = client.post("/v2/images/generations", headers={**HEADERS, REQUEST_ID_HEADER: RID.upper()},
                                   json={"prompt": "private prompt"})
    finally:
        dispatcher.close()
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "10"
    assert response.json() == {
        "error": {"param": None, "code": "server_busy", "type": "invalid_request_error",
                  "message": "Image workers or eligible accounts are busy."},
        "summary": {"outcome": "failed", "requested_images": 1, "response_images": 0, "reason": "server_busy"},
    }
    messages = [r.getMessage() for r in caplog.records if r.name == "cgimg.http_capacity"]
    assert len(messages) == 1
    event = json.loads(messages[0])
    assert now <= event.pop("sampled_at") <= time.time()
    assert event == {"event": "image_admission_rejected", "reason": "no_eligible_accounts",
                     "sub2api_request_id": RID, "max_workers": 4, "active_workers": 0,
                     "candidate_rows": 7, "positive_quota_rows": 6, "eligible_rows": 0,
                     "excluded_rows": {"retained_generation_lease": 1, "alias_conflict": 1,
                                       "maintenance_lease": 1, "pending_generation_lease": 1,
                                       "refresh_cooldown": 1, "quota_cooldown": 1, "other_lease": 1}}


def test_short_edit_overlap_waits_without_parallel_validation(monkeypatch, tmp_path):
    from tests.test_http_edits import post

    entered, finish = threading.Event(), threading.Event()
    original = http_api.read_edit_request
    durations = []

    async def hold_first(request, model):
        if not entered.is_set():
            entered.set()
            assert await anyio.to_thread.run_sync(finish.wait, 3)
        else:
            assert finish.is_set()
        return await original(request, model)

    def wait_for_slot(seconds):
        durations.append(seconds)
        if seconds <= 0.25:
            finish.set()
        return move_on_after(seconds)

    move_on_after = anyio.move_on_after
    monkeypatch.setattr(http_api, "read_edit_request", hold_first)
    monkeypatch.setattr(anyio, "move_on_after", wait_for_slot)
    monkeypatch.setenv("CGIMG_IMAGE_EVENT_LOG_DIR", str(tmp_path))
    app = http_api.create_app(KEY)
    app.state.accounts = lambda: [{}]
    app.state.generate = lambda _: [{"b64_json": "fixture"}]
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as callers:
        first = callers.submit(post, client, headers=HEADERS)
        assert entered.wait(2)
        second = post(client, headers=HEADERS)
        assert first.result(timeout=3).status_code == second.status_code == 200
    assert 0.25 in durations
    rows = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert len([r for r in rows if r["event"] == "image_edit_upload_timing" and r["wait_ms"] >= 0]) == 2


def test_busy_edit_validation_excludes_unread_accounts_and_untrusted_request_id(monkeypatch, caplog):
    entered, finish = threading.Event(), threading.Event()
    caplog.set_level("INFO", logger="uvicorn.error")

    async def hold_validation(request, model):
        entered.set()
        assert await anyio.to_thread.run_sync(finish.wait, 5)
        raise http_api.failure(400, "invalid_request", "Incomplete edit.")

    monkeypatch.setattr(http_api, "read_edit_request", hold_validation)
    app = http_api.create_app(KEY)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as callers:
        first = callers.submit(client.post, "/v2/images/edits", headers=HEADERS)
        try:
            assert entered.wait(5)
            response = client.post("/v2/images/edits", headers={**HEADERS, REQUEST_ID_HEADER: "secret-private-id"})
        finally:
            finish.set()
        assert first.result(timeout=5).status_code == 400
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "10"
    assert response.json()["error"]["message"] == "Reference upload validation is busy."
    events = [json.loads(r.getMessage()) for r in caplog.records if r.name == "cgimg.http_capacity"]
    assert len(events) == 1
    assert events[0].pop("sampled_at") > 0
    assert events[0] == {"event": "image_admission_rejected", "reason": "edit_upload_busy", "max_workers": 4}
    summaries = [json.loads(record.getMessage()) for record in caplog.records
                 if record.getMessage().startswith('{"event":"image_request_result"')]
    summary, = [event for event in summaries if event["http_status"] == 429]
    assert summary.pop("duration_ms") >= 0
    assert summary == {"event": "image_request_result", "route": "edit", "requested_images": None,
                       "response_images": 0, "outcome": "failed", "http_status": 429,
                       "error_code": "server_busy", "transport": "json"}


def enroll(ident, remaining):
    email = f"fixture-{ident}@example.test"
    http_managed.receive("auth", ident, {
        "expected_target_instance": "image", "operation_id": str(uuid4()), "managed_revision": 1,
        "desired_state": "active", "reason": "enroll", "permanent": False,
        "credentials": {"expected_email": email, "access_token": f"token-{ident}",
                        "refresh_token": f"refresh-{ident}"}}, b"k" * 32)
    work = http_managed.claim_maintenance()
    http_managed.complete_validation(work, Proof(f"user-{ident}", email, "personal", remaining,
                                                http_managed.timestamp(time.time() + 600), 5))
    return work.account_id


def test_configured_empty_quota_pool_is_ready_but_rejects_dispatch(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path))
    enroll(7, 0)
    with TestClient(http_api.create_app(KEY)) as client:
        ready = client.get("/readyz", headers=HEADERS)
        assert ready.status_code == 200 and ready.json()["accounts"] == 0
        response = client.post("/v2/images/generations", json={"prompt": "tree"}, headers=HEADERS)
        assert response.status_code == 429 and response.json()["error"]["code"] == "server_busy"
    admission, = [json.loads(record.getMessage()) for record in caplog.records
                  if record.name == "cgimg.http_capacity"]
    assert admission["configured_rows"] == 1
    assert admission["excluded_rows"] == {"quota_zero": 1}


def test_readiness_does_not_assign_dispatch_id_to_legacy_account(tmp_path, monkeypatch):
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path))
    http_accounts._save_all([{"access_token": "token"}])
    store = tmp_path / "auth.json"
    before = store.read_bytes()
    with TestClient(http_api.create_app(KEY)) as client:
        ready = client.get("/readyz", headers=HEADERS)
        assert ready.status_code == 200 and ready.json()["accounts"] == 1
    assert store.read_bytes() == before
    assert not (tmp_path / "auth.lock").exists()


def test_readiness_counts_only_distinct_eligible_accounts(tmp_path, monkeypatch):
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path))
    account_id = enroll(7, 5)
    work = http_managed.claim_generation(account_id, 60)
    with http_accounts._locked():
        rows = http_accounts._read_all()
        rows.extend([{"access_token": "same-owner", "email": "fixture-7@example.test"},
                     {"access_token": "cooling", "restore_at": time.time() + 60},
                     {"access_token": "invalid", "restore_at": 10**400}])
        http_accounts._save_all(rows)
    with TestClient(http_api.create_app(KEY)) as client:
        ready = client.get("/readyz", headers=HEADERS)
        assert ready.status_code == 200 and ready.json()["accounts"] == 0
        http_managed_usage.finish(work, "worker_start_failed")
        ready = client.get("/readyz", headers=HEADERS)
        assert ready.status_code == 200 and ready.json()["accounts"] == 1


def test_two_processes_cannot_submit_or_debit_the_same_last_slot(tmp_path, monkeypatch):
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path))
    account_id = enroll(7, 1)
    code = """
import sys

from cgimg import http_managed as managed, http_managed_usage as usage
from cgimg.http_leases import LeaseBusy

print("ready", flush=True)
sys.stdin.readline()
try:
    work = managed.claim_generation(sys.argv[1], 60)
except LeaseBusy:
    print("busy")
else:
    managed.mark_submit(work)
    managed.generated(work)
    usage.finish(work)
    print("submitted")
"""
    processes = []
    try:
        for _ in range(2):
            processes.append(subprocess.Popen([sys.executable, "-c", code, account_id],
                                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                              stderr=subprocess.PIPE, text=True))
        for child in processes:
            readable, _, _ = select.select([child.stdout], [], [], 5)
            assert readable and child.stdout.readline().strip() == "ready"
        for child in processes:
            child.stdin.write("start\n")
            child.stdin.flush()
        results = []
        for child in processes:
            stdout, stderr = child.communicate(timeout=5)
            assert child.returncode == 0, stderr
            results.append(stdout.strip())
        assert sorted(results) == ["busy", "submitted"]
    finally:
        for child in processes:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=5)
    row = http_managed.query("auth", 7)["row"]
    assert row["quota_remaining"] == 0
    assert row["cycle_success_ranges"] == [[5, 5]]
    events = row["recent_usage"]
    assert len(events) == 1 and events[0]["charge"] == "used"


@pytest.mark.parametrize("maintenance_first", [True, False])
def test_dispatch_and_maintenance_claim_different_accounts(tmp_path, monkeypatch, caplog, maintenance_first):
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path))
    caplog.set_level("INFO", logger="uvicorn.error")
    first, second = enroll(7, 2), enroll(8, 2)
    with http_accounts._locked():
        rows = http_accounts._read_all()
        rows[0][http_managed.M]["next_check_at"] = http_managed.timestamp(time.time() - 1)
        http_accounts._save_all(rows)

    maintenance, submitted = [], []
    claim_generation = http_managed.claim_generation

    def claim_with_race(identifier, duration):
        if identifier == first and maintenance_first:
            maintenance.append(http_managed.claim_maintenance())
        work = claim_generation(identifier, duration)
        if identifier == first and not maintenance_first:
            maintenance.append(http_managed.claim_maintenance())
        return work

    def generate_with_fixture(work, _payload, _timeout):
        http_managed.mark_submit(work)
        submitted.append(work.account_id)
        http_managed.generated(work)
        http_managed_usage.finish(work)
        return [{"b64_json": "fixture"}]

    monkeypatch.setattr(http_managed, "claim_generation", claim_with_race)
    monkeypatch.setattr(http_dispatch, "run_managed", generate_with_fixture)
    with TestClient(http_api.create_app(KEY)) as client:
        response = client.post("/v2/images/generations", json={"prompt": "tree"},
                               headers={**HEADERS, REQUEST_ID_HEADER: RID})
    assert response.status_code == 200
    events = [json.loads(record.getMessage()) for record in caplog.records
              if record.getMessage().startswith('{"event":"image_admission_')]
    event, = events
    assert event["initial_attempts"] == 1
    assert event["initial_conflicts"] == int(maintenance_first)
    assert event["pool_lock_wait_ms"] >= 0
    assert event["sub2api_request_id"] == RID
    if not maintenance_first:
        assert event["event"] == "image_admission_attempts" and event["retry_attempts"] == 0
        assert maintenance == [None]
        assert submitted == [first]
        return
    assert [work.account_id for work in maintenance] == [first]
    assert submitted == [second]
    http_managed.release(maintenance[0])
    assert event["event"] == "image_admission_reselection" and event["rejected"] == {"lease_conflict": 1}
    assert (event["retry_attempts"], event["retry_successes"], event["retry_unavailable"]) == (1, 1, 0)
