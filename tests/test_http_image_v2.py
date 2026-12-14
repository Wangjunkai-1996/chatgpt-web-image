"""Exercise the opt-in image protocol with synthetic in-process requests."""
import json
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from cgimg import http_api, http_edits, http_image_stream
from cgimg.http_capacity import CapacityError, RequestDeadlineExceeded
from cgimg.http_image_summary import completed_summary
from cgimg.http_image_trace import ImageResultError
from tests.test_http_api import HEADERS, KEY
from tests.test_http_api_migration import CREATED
from tests.test_http_dispatch import accounts, make_dispatcher
from tests.test_http_edits import picture
from tests.test_http_image_sse import assert_completed, completed_image
from tests.test_http_request_logging import results


@pytest.fixture
def api(monkeypatch):
    monkeypatch.delenv("CGIMG_IMAGE_EVENT_LOG_DIR", raising=False)
    monkeypatch.setenv("CGIMG_TASK_TIMEOUT", "30")
    clock = SimpleNamespace(time=lambda: CREATED, monotonic=time.monotonic)
    monkeypatch.setattr(http_api, "time", clock)
    monkeypatch.setattr(http_image_stream, "time", clock)
    app = http_api.create_app(KEY, enable_v2=True)
    app.state.accounts = lambda: [object()]
    app.state.generate = lambda _: pytest.fail("Unexpected dispatch")
    with TestClient(app) as client:
        yield app, client


def post(client, version, route, *, stream=False, count=4, headers=HEADERS):
    root = f"/v{version}/images"
    if route == "generate":
        return client.post(f"{root}/generations", headers=headers,
                           json={"prompt": "Draw a tree", "n": count, "stream": stream})
    fields = [("prompt", (None, "Draw a tree")), ("n", (None, str(count))),
              ("stream", (None, str(stream).lower())), ("image", ("reference.png", picture(), "image/png"))]
    return client.post(f"{root}/edits", headers=headers, files=fields)


@pytest.mark.parametrize("route", ["generate", "edit"])
@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
@pytest.mark.parametrize("reason", ["capacity", "result_timeout", None])
def test_success_matches_v1_after_removing_one_summary(api, make_dispatcher, caplog, route, stream, reason):
    app, client = api
    caplog.set_level("INFO", logger="uvicorn.error")
    image = completed_image()
    item = image if stream else {"b64_json": image["b64_json"]}
    requested = 4 if reason else 2
    responses = []
    for version in (1, 2):
        rows, calls, dispatches = accounts(3), [], []

        def run(identifier, _payload):
            calls.append(identifier)
            if reason == "capacity" and len(calls) == 2:
                rows.clear()
            if reason == "result_timeout" and len(calls) == 3:
                raise ImageResultError("result_poll_timeout")
            return [item]

        dispatcher = make_dispatcher(rows, run, limit=1, batch_concurrency=1)

        def generate(payload):
            dispatches.append(payload.n)
            return dispatcher.generate(payload)

        app.state.generate = generate
        response = post(client, version, route, stream=stream, count=requested)
        assert response.status_code == 200
        assert dispatches == [requested]
        assert len(calls) == (3 if reason == "result_timeout" else 2)
        assert not any(dispatcher.activity().values())
        responses.append(response)

    old, new = responses
    expected = {"outcome": "partial" if reason else "complete", "requested_images": requested,
                "response_images": 2, "reason": reason}
    if stream:
        assert_completed(old, "image_edit.completed" if route == "edit" else "image_generation.completed",
                         [image, image])
        assert new.headers.multi_items() == old.headers.multi_items()
        blocks = new.content.split(b"\n\n")
        assert blocks[-2:] == [b"data: [DONE]", b""]
        event, payload = blocks.pop(-3).split(b"\n", 1)
        assert event == b"event: image_batch.completed"
        assert payload.startswith(b"data: ")
        assert json.loads(payload[6:]) == {"type": "image_batch.completed", "summary": expected}
        assert b"\n\n".join(blocks) == old.content
    else:
        assert old.json() == {"created": CREATED, "data": [item, item]}
        assert new.json() == {**old.json(), "summary": expected}
    events = results(caplog)
    assert [(row["requested_images"], row["response_images"], row["outcome"]) for row in events] == [
        (requested, 2, expected["outcome"]),
    ] * 2


@pytest.mark.parametrize("route", ["generate", "edit"])
@pytest.mark.parametrize("result,status,code", [
    ("empty", 502, "image_generation_failed"),
    ("invalid-sse", 502, "image_generation_failed"),
    ("local_file_required", 422, "image_local_file_required"),
    ("capacity", 429, "server_busy"),
    ("result_poll_timeout", 502, "image_request_timeout"),
    ("deadline", 504, "image_request_timeout"),
])
def test_failed_stream_responds_before_headers(api, caplog, route, result, status, code):
    app, client = api
    caplog.set_level("INFO", logger="uvicorn.error")
    calls = []

    def run(payload):
        calls.append(payload.n)
        if result == "empty":
            return []
        if result == "invalid-sse":
            return [completed_image(), {"b64_json": "fixture-private-output"}]
        if result == "capacity":
            raise CapacityError("fixture-private", reason="worker_limit")
        if result == "deadline":
            raise RequestDeadlineExceeded("fixture-private")
        raise ImageResultError(result)

    app.state.generate = run
    old = post(client, 1, route, stream=True)
    new = post(client, 2, route, stream=True)
    assert old.status_code == new.status_code == status
    assert new.headers["content-type"] == old.headers["content-type"] == "application/json"
    assert new.json() == {**old.json(), "summary": {"outcome": "failed", "requested_images": 4,
                                                   "response_images": 0, "reason": code}}
    assert old.json()["error"]["code"] == code
    assert new.headers.get("retry-after") == old.headers.get("retry-after") == ("10" if status == 429 else None)
    assert calls == [4, 4]
    assert [(row["response_images"], row["error_code"]) for row in results(caplog)] == [(0, code)] * 2
    assert b"fixture-private" not in new.content and b"[DONE]" not in new.content


def test_early_errors_require_a_matched_image_route(api, monkeypatch, caplog):
    _, client = api
    caplog.set_level("INFO", logger="uvicorn.error")
    unauthorized = post(client, 2, "generate", headers={})
    malformed = client.post("/v2/images/generations", headers={**HEADERS, "Content-Type": "application/json"},
                            content=b"{")
    invalid = post(client, 2, "generate", count=0)
    monkeypatch.setattr(http_edits, "MAX_REFERENCE_BYTES", 20)
    upload = post(client, 2, "edit")
    model_response = client.get("/v2/models", headers=HEADERS)
    assert model_response.json() == client.get("/v1/models", headers=HEADERS).json()
    assert client.get("/v2/models").status_code == 401
    assert unauthorized.headers["www-authenticate"] == "Bearer"
    for response, status, code in [(unauthorized, 401, "invalid_api_key"), (malformed, 400, "invalid_request"),
                                   (invalid, 400, "invalid_request"), (upload, 413, "image_upload_too_large")]:
        assert response.status_code == status
        assert response.json()["summary"] == {"outcome": "failed", "requested_images": None,
                                               "response_images": 0, "reason": code}
    assert [row["http_status"] for row in results(caplog)] == [400, 413]


def test_default_factory_registers_v1_only(tmp_path, monkeypatch):
    key = tmp_path / "key"
    key.write_text(KEY, encoding="ascii")
    monkeypatch.setenv("CGIMG_API_KEY_FILE", str(key))
    monkeypatch.setattr(http_api.http_management_api.Settings, "from_env", lambda: None)
    monkeypatch.delenv("CGIMG_ENABLE_IMAGE_API_V1", raising=False)
    monkeypatch.delenv("CGIMG_ENABLE_IMAGE_API_V2", raising=False)
    paths = {route.path for route in http_api.application().routes}
    assert {"/v1/models", "/v1/images/generations", "/v1/images/edits"} <= paths
    assert not any(path.startswith("/v2") for path in paths)
    monkeypatch.setenv("CGIMG_ENABLE_IMAGE_API_V2", "1")
    paths = {route.path for route in http_api.application().routes}
    assert {path for path in paths if path.startswith("/v2")} == {
        "/v2/models", "/v2/images/generations", "/v2/images/edits",
    }


@pytest.mark.parametrize("reason,expected", [
    ("worker_limit", "capacity"), ("pool_lock_busy", "capacity"), ("no_eligible_accounts", "capacity"),
    ("no_accounts_configured", "capacity"), ("replacement_shortfall", "capacity"), ("reselection_exhausted", "capacity"),
    ("upstream_quota_exhausted", "capacity"), ("request_deadline", "request_deadline"),
    ("result_poll_timeout", "result_timeout"), ("submit_failed", "processing_failed"),
    ("upscale_failed", "processing_failed"), ("content_policy_violation", "processing_failed"),
    ("local_file_required", "processing_failed"), ("text_only_response", "processing_failed"),
    ("image_result_missing", "processing_failed"), ("image_upstream_turn_error", "processing_failed"),
    ("mixed_worker_errors", "mixed"), ("reservation_failed", "unknown"), ("worker_failed", "unknown"),
    (None, "unknown"), ("fixture-private-reason", "unknown"),
])
def test_partial_stop_reason_vocabulary(reason, expected):
    assert completed_summary(4, 2, reason)["reason"] == expected
    assert completed_summary(2, 2, reason)["reason"] is None
