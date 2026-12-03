"""Verify private admission evidence at the HTTP boundary without calling upstream."""
from concurrent.futures import ThreadPoolExecutor
import json
import threading
import time

import anyio
from fastapi.testclient import TestClient

from cgimg import http_api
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
            response = client.post("/v1/images/generations", headers={**HEADERS, REQUEST_ID_HEADER: RID.upper()},
                                   json={"prompt": "private prompt"})
    finally:
        dispatcher.close()
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "10"
    assert response.json() == {"error": {"param": None, "code": "server_busy", "type": "invalid_request_error",
                                         "message": "Image workers or eligible accounts are busy."}}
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


def test_busy_edit_validation_excludes_unread_accounts_and_untrusted_request_id(monkeypatch, caplog):
    entered, finish = threading.Event(), threading.Event()

    async def hold_validation(request, model):
        entered.set()
        assert await anyio.to_thread.run_sync(finish.wait, 5)
        raise http_api.failure(400, "invalid_request", "Incomplete edit.")

    monkeypatch.setattr(http_api, "read_edit_request", hold_validation)
    app = http_api.create_app(KEY)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as callers:
        first = callers.submit(client.post, "/v1/images/edits", headers=HEADERS)
        try:
            assert entered.wait(5)
            response = client.post("/v1/images/edits", headers={**HEADERS, REQUEST_ID_HEADER: "secret-private-id"})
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
