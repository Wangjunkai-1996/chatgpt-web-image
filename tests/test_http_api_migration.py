"""Exercise v2 partial responses and retained diagnostics for each stop reason."""
import json
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from cgimg import http_api, http_image_stream
from cgimg.http_image_trace import REQUEST_ID_HEADER, ImageResultError
from tests.test_http_api import HEADERS, KEY
from tests.test_http_dispatch import accounts, make_dispatcher
from tests.test_http_edits import post as edit
from tests.test_http_image_sse import assert_completed, completed_image


CREATED = 1797120000
PROMPT = "fixture private prompt"
SCENARIOS = {
    "11111111-abcd-4111-8111-111111111111": "no_eligible_accounts",
    "22222222-abcd-4222-8222-222222222222": "result_poll_timeout",
}


@pytest.mark.parametrize("route", ["generate", "edit"])
@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
def test_v2_partial_reason_matches_retained_diagnostics(route, stream, make_dispatcher, monkeypatch, tmp_path):
    archive = tmp_path / "events"
    monkeypatch.setenv("CGIMG_IMAGE_EVENT_LOG_DIR", str(archive))
    monkeypatch.setenv("CGIMG_TASK_TIMEOUT", "30")
    fixed_clock = SimpleNamespace(time=lambda: CREATED, monotonic=time.monotonic)
    monkeypatch.setattr(http_api, "time", fixed_clock)
    monkeypatch.setattr(http_image_stream, "time", fixed_clock)

    app = http_api.create_app(KEY)
    app.state.accounts = lambda: [object()]
    png = completed_image()
    worker_image = png if stream else {"b64_json": png["b64_json"]}
    headers_by_reason = []

    with TestClient(app) as client:
        for request_id, reason in SCENARIOS.items():
            rows, calls = accounts(3), []

            def run(identifier, _payload):
                calls.append(identifier)
                if reason == "no_eligible_accounts" and len(calls) == 2:
                    rows.clear()
                if reason == "result_poll_timeout" and len(calls) == 3:
                    raise ImageResultError("result_poll_timeout")
                return [worker_image]

            dispatcher = make_dispatcher(rows, run, limit=1, batch_concurrency=1)
            app.state.generate = dispatcher.generate
            headers = {**HEADERS, REQUEST_ID_HEADER: request_id.upper()}
            if route == "edit":
                response = edit(client, headers=headers,
                                fields={"prompt": PROMPT, "n": 4, "stream": str(stream).lower()})
            else:
                response = client.post("/v2/images/generations", headers=headers,
                                       json={"model": "gpt-image-2", "prompt": PROMPT, "n": 4, "stream": stream})
            headers_by_reason.append({name: value for name, value in response.headers.items()
                                      if name != "content-length"})
            assert len(calls) == (2 if reason == "no_eligible_accounts" else 3)
            assert not any(dispatcher.activity().values())
            assert response.status_code == 200
            assert "retry-after" not in response.headers
            wire_reason = "capacity" if reason == "no_eligible_accounts" else "result_timeout"
            summary = {"outcome": "partial", "requested_images": 4, "response_images": 2, "reason": wire_reason}
            if stream:
                event_type = "image_edit.completed" if route == "edit" else "image_generation.completed"
                assert_completed(response, event_type, [png, png], summary=summary)
                payloads = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
                assert [event["created_at"] for event in payloads if event["type"] == event_type] == [CREATED, CREATED]
            else:
                assert response.json() == {"created": CREATED, "data": [worker_image, worker_image], "summary": summary}
    capacity, timeout = headers_by_reason
    assert capacity == timeout

    raw = (archive / "events.jsonl").read_text()
    assert all(secret not in raw for secret in (PROMPT, KEY, "token-0", "user-0@example.test", png["b64_json"]))
    events = [json.loads(line) for line in raw.splitlines()]
    summaries = [row for row in events if row["event"] == "image_request_result"]
    admissions = [row for row in events if row["event"] == "image_request_admission"]
    assert [row["sub2api_request_id"] for row in summaries] == list(SCENARIOS)
    assert [(row["sub2api_request_id"], row["stop_reason"]) for row in admissions] == list(SCENARIOS.items())
    for summary, admission in zip(summaries, admissions, strict=True):
        assert summary["case_id"] == admission["case_id"]
        assert summary["route"] == route
        assert summary["requested_images"] == admission["requested_images"] == 4
        assert summary["response_images"] == 2
        assert summary["outcome"] == "partial"
        assert summary["http_status"] == 200 and summary["error_code"] is None
        assert summary["transport"] == ("sse" if stream else "json")
        assert "stop_reason" not in summary
