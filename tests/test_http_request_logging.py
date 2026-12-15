"""Request summaries report prepared responses through both Images routes."""
import json
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from cgimg import http_event_log
from cgimg.http_api import create_app
from cgimg.http_capacity import log_admission
from cgimg.http_error_report import report
from cgimg.http_image_trace import ImageResultError, REQUEST_ID_HEADER
from tests.test_http_api import HEADERS, KEY, api
from tests.test_http_edits import post as edit
from tests.test_http_image_sse import completed_image

GENERATE = "/v2/images/generations"


def results(caplog):
    return [json.loads(record.getMessage()) for record in caplog.records
            if record.name == "uvicorn.error" and record.getMessage().startswith('{"event":"image_request_result"')]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("count", [1, 2])
def test_response_logs_actual_image_count(api, caplog, stream, count):
    app, client = api
    caplog.set_level("INFO", logger="uvicorn.error")
    rid = str(uuid4())
    app.state.generate = lambda _: [completed_image()] * count
    response = client.post(GENERATE, headers={**HEADERS, REQUEST_ID_HEADER: rid.upper()},
                           json={"prompt": "private prompt", "n": 2, "stream": stream})
    assert response.status_code == 200
    event, = results(caplog)
    assert event.pop("duration_ms") >= 0
    assert event == {"event": "image_request_result", "route": "generate", "requested_images": 2,
                     "response_images": count, "outcome": "partial" if count == 1 else "complete",
                     "http_status": 200, "error_code": None, "transport": "sse" if stream else "json",
                     "sub2api_request_id": rid}


def test_only_authenticated_image_responses_log_and_use_public_errors(api, caplog):
    app, client = api
    caplog.set_level("INFO", logger="uvicorn.error")
    assert client.post(GENERATE, json={"prompt": "tree"}).status_code == 401
    assert client.post(GENERATE, headers={**HEADERS, "Content-Type": "application/json"},
                       content=b"{").status_code == 400
    assert client.get("/v2/models", headers=HEADERS).status_code == 200
    assert client.post(GENERATE, headers=HEADERS, json={"n": 0}).status_code == 400
    assert client.post("/v2/images/edits", headers=HEADERS, json={"prompt": "tree"}).status_code == 400
    app.state.generate = lambda _: [{"b64_json": "private worker response"}]
    assert edit(client, headers={**HEADERS, REQUEST_ID_HEADER: "private id"},
                fields={"stream": "true", "n": 2}).status_code == 502

    def fail(_):
        raise ImageResultError("result_poll_timeout")

    app.state.generate = fail
    assert client.post(GENERATE, headers=HEADERS, json={"prompt": "tree"}).status_code == 502
    events = results(caplog)
    assert [(event["route"], event["http_status"], event["error_code"], event["requested_images"])
            for event in events] == [
        ("generate", 400, "invalid_request", None), ("edit", 400, "invalid_request", None),
        ("edit", 502, "image_generation_failed", 2), ("generate", 502, "image_request_timeout", 1),
    ]
    assert all(event["outcome"] == "failed" and event["transport"] == "json"
               and event["response_images"] == 0 and "sub2api_request_id" not in event for event in events)
    assert [event["request_stage"] for event in events] == ["validate", "edit_upload", "response", "dispatch"]
    assert "private worker response" not in caplog.text and "private id" not in caplog.text


def test_invalid_fields_never_log_arbitrary_names_or_data(api, caplog):
    _, client = api
    caplog.set_level("INFO", logger="uvicorn.error")
    for fields in ({"size": "private value"}, {"private field": "private value"}):
        response = client.post(GENERATE, headers=HEADERS, json={"prompt": "private", **fields})
        assert response.status_code == 400
    first, second = results(caplog)
    assert first["error_param"] == "size" and "error_param" not in second
    assert "private" not in json.dumps([first, second])


def test_concurrent_generate_and_edit_keep_independent_request_ids(api, caplog):
    app, client = api
    caplog.set_level("INFO", logger="uvicorn.error")
    generated, edited = str(uuid4()), str(uuid4())
    app.state.generate = lambda payload: [completed_image()] * payload.n
    with ThreadPoolExecutor(max_workers=2) as callers:
        first = callers.submit(client.post, GENERATE, headers={**HEADERS, REQUEST_ID_HEADER: generated},
                               json={"prompt": "tree", "n": 2})
        second = callers.submit(edit, client, headers={**HEADERS, REQUEST_ID_HEADER: edited},
                                fields={"stream": "true"})
        assert first.result(timeout=5).status_code == second.result(timeout=5).status_code == 200
    assert sorted((event["sub2api_request_id"], event["route"], event["response_images"])
                  for event in results(caplog)) == sorted([(generated, "generate", 2), (edited, "edit", 1)])


def test_private_request_events_survive_application_recreation(monkeypatch, tmp_path):
    directory = tmp_path / "image-events"
    monkeypatch.setenv("CGIMG_IMAGE_EVENT_LOG_DIR", str(directory))
    request_ids = [str(uuid4()), str(uuid4())]

    for rid in request_ids:
        app = create_app(KEY)
        app.state.accounts = lambda: [object()]

        def generate(payload):
            log_admission({"event": "image_request_admission", "initial_wait_ms": 1.25,
                           "prompt": payload.prompt, "lease": "private lease"},
                          payload._sub2api_request_id, routine=True)
            return [completed_image()]

        app.state.generate = generate
        with TestClient(app) as client:
            response = client.post(GENERATE, headers={**HEADERS, REQUEST_ID_HEADER: rid},
                                   json={"prompt": "private prompt", "n": 2})
            assert response.status_code == 200

    records = [json.loads(line) for line in (directory / "events.jsonl").read_text().splitlines()]
    assert [(row["event"], row["sub2api_request_id"]) for row in records] == [
        (event, rid) for rid in request_ids for event in ("image_request_admission", "image_request_result")
    ]
    assert records[0]["initial_wait_ms"] == 1.25 and records[1]["outcome"] == "partial"
    assert all(row["at"].endswith("+00:00") for row in records)
    assert all("prompt" not in row and "lease" not in row for row in records)
    assert directory.stat().st_mode & 0o777 == 0o700


def test_retained_image_events_rotate_with_bounded_backups(monkeypatch, tmp_path):
    monkeypatch.setattr(http_event_log, "_MAX_BYTES", 196)
    with http_event_log.image_event_log(str(tmp_path)):
        for i in range(8):
            http_event_log.retain_image_event({"event": "image_request_result", "duration_ms": i})
    assert {path.name for path in tmp_path.iterdir()} == {
        "events.jsonl", "events.jsonl.1", "events.jsonl.2", "events.jsonl.3",
    }
    newest = json.loads((tmp_path / "events.jsonl").read_text().splitlines()[-1])
    assert newest["duration_ms"] == 7


def test_json_encoding_failure_is_sanitized_and_archived(monkeypatch, tmp_path):
    monkeypatch.setenv("CGIMG_IMAGE_EVENT_LOG_DIR", str(tmp_path))
    app = create_app(KEY)
    app.state.accounts = lambda: [object()]
    app.state.generate = lambda _: [{"b64_json": "private worker output", "metadata": object()}]
    with TestClient(app) as client:
        response = client.post(GENERATE, headers=HEADERS, json={"prompt": "private prompt"})
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "image_generation_failed"
    issue, = report(tmp_path)["issues"]
    assert issue["reason"] == "response_failed"
    case = report(tmp_path, case_id=issue["case_id"])
    assert case["diagnosis"]["delivery"]["request_stage"] == "response"
    assert case["diagnosis"]["delivery"]["response_images"] == 0
    assert "private" not in response.text and "private" not in json.dumps(case)
