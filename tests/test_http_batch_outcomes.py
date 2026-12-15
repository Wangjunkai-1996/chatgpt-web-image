"""Replay identical offline worker outcomes through both Images routes and transports."""
from concurrent.futures import Future

import pytest

from cgimg import http_dispatch as dispatch
from tests.test_http_admission_stop import admission
from tests.test_http_api import HEADERS, api, post
from tests.test_http_dispatch import accounts, make_dispatcher, payload
from tests.test_http_edits import post as edit
from tests.test_http_image_sse import assert_completed, completed_image
from tests.test_http_request_logging import results


GENERIC = (RuntimeError, 502, "image_generation_failed")
UPSCALE = (dispatch.SuperResolutionError, 503, "upscale_failed")
DEADLINE = (dispatch.RequestDeadlineExceeded, 504, "image_request_timeout")
POLL = (dispatch.ImageResultError, 502, "image_request_timeout")
MISSING = (dispatch.ImageResultError, 502, "image_result_missing")
MIXED = "mixed_worker_errors"
PARTIAL_REASONS = {"worker_failed": "unknown", "submit_failed": "processing_failed", MIXED: "mixed",
                   "request_deadline": "request_deadline", "result_poll_timeout": "result_timeout"}


def image(color, stream):
    item = completed_image(color=color)
    return item if stream else {"b64_json": item["b64_json"]}


def controlled_futures(monkeypatch, dispatcher, reverse, submit_error=None):
    queued = []

    def submit(function, *args):
        future = Future()
        future.run_test_worker = lambda: function(*args)
        queued.append(future)
        if submit_error and len(queued) == 2:
            raise submit_error
        return future

    def collect(futures):
        for future in reversed(list(futures)) if reverse else futures:
            try:
                future.set_result(future.run_test_worker())
            except Exception as exc:
                future.set_exception(exc)
            yield future

    monkeypatch.setattr(dispatcher._executor, "submit", submit)
    monkeypatch.setattr(dispatch, "as_completed", collect)
    return queued


@pytest.mark.parametrize("route", ["generate", "edit"])
@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
@pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reverse"])
@pytest.mark.parametrize("jobs,width,forward,backward,stop,error", [
    (["red", "blue"], 2, ["red", "blue"], ["blue", "red"], None, None),
    (["red", "blue", "green", "empty"], 2, ["red", "blue", "green"], ["blue", "red", "green"],
     "worker_failed", None),
    (["red", "failure"], 1, ["red"], ["red"], "worker_failed", None),
    (["red", "submit_failed"], 2, ["red"], ["red"], "submit_failed", None),
    (["rejected", "blue"], 1, ["blue"], ["blue"], None, None),
    (["empty"], 1, [], [], "worker_failed", GENERIC),
    (["upscale"], 1, [], [], "upscale_failed", UPSCALE),
    (["upscale", "failure"], 2, [], [], MIXED, GENERIC),
    (["upscale", "empty"], 2, [], [], MIXED, GENERIC),
    (["image_result_missing"] * 2, 2, [], [], "image_result_missing", MISSING),
    (["image_result_missing", "local_file_required"], 2, [], [], MIXED, GENERIC),
    (["private_a", "private_b"], 2, [], [], "worker_failed", GENERIC),
    (["upscale", "deadline"], 2, [], [], MIXED, UPSCALE),
    (["upscale", "deadline", "red"], 3, ["red"], ["red"], MIXED, None),
    (["deadline"], 1, [], [], "request_deadline", DEADLINE),
    (["deadline", "image_result_missing"], 2, [], [], MIXED, DEADLINE),
    (["deadline", "red"], 2, ["red"], ["red"], "request_deadline", None),
    (["result_poll_timeout"], 1, [], [], "result_poll_timeout", POLL),
    (["result_poll_timeout", "red"], 2, ["red"], ["red"], "result_poll_timeout", None),
], ids=lambda item: "-".join(item) if isinstance(item, list) and item else None)
def test_batch_outcome(api, make_dispatcher, monkeypatch, caplog, route, stream, reverse,
                       jobs, width, forward, backward, stop, error):
    app, client = api
    caplog.set_level("INFO", logger="uvicorn.error")
    finished, observed = [], []
    failures = {"upscale": dispatch.SuperResolutionError("private upscale detail"),
                "deadline": dispatch.RequestDeadlineExceeded("private deadline detail"),
                "failure": RuntimeError("private failure detail")}

    def run(identifier, request):
        job = jobs[int(identifier)]
        finished.append((int(identifier), request.n))
        if job == "empty":
            return []
        if job == "rejected":
            raise dispatch.PreSubmissionRejection("lease_conflict")
        if job in failures:
            raise failures[job]
        if job in ("red", "blue", "green"):
            return [image(job, request.stream)]
        raise dispatch.ImageResultError(job)

    count = len(jobs) - jobs.count("rejected")
    dispatcher = make_dispatcher(accounts(len(jobs)), run, batch_concurrency=width)
    submit_error = RuntimeError("private submit error") if "submit_failed" in jobs else None
    queued = controlled_futures(monkeypatch, dispatcher, reverse, submit_error)

    def record(request):
        try:
            data = dispatcher.generate(request)
        except Exception as exc:
            observed.append(exc)
            raise
        observed.append(data)
        return data

    app.state.generate = record
    if route == "edit":
        response = edit(client, headers=HEADERS, fields={"n": count, "stream": str(stream).lower()})
    else:
        response = post(client, n=count, stream=stream)

    expected = [image(color, stream) for color in (backward if reverse else forward)]
    assert len(queued) == len(jobs)
    assert sorted(finished) == [(i, 1) for i, job in enumerate(jobs) if job != "submit_failed"]
    assert dispatcher.active_count == dispatcher.activity()["active_image_requests"] == 0
    actual, = observed
    if error:
        exception, status, code = error
        assert type(actual) is exception
        if exception is dispatch.ImageResultError:
            assert actual.reason == stop
        elif exception is RuntimeError:
            assert str(actual) == "No image worker succeeded"
        else:
            assert actual is failures["upscale" if error == UPSCALE else "deadline"]
        assert response.status_code == status
        assert response.headers["content-type"] == "application/json"
        assert response.json()["error"]["code"] == code
        assert "private" not in response.text
    else:
        status, code = 200, None
        assert actual == expected
        batch_summary = {"outcome": "partial" if stop else "complete", "requested_images": count,
                         "response_images": len(expected), "reason": PARTIAL_REASONS[stop] if stop else None}
        if stream:
            event = "image_edit.completed" if route == "edit" else "image_generation.completed"
            assert_completed(response, event, expected, summary=batch_summary)
        else:
            body = response.json()
            assert response.status_code == 200 and type(body["created"]) is int
            assert body == {"created": body["created"], "data": expected, "summary": batch_summary}

    summary = admission(caplog)
    assert ("stop_reason" in summary) == (stop is not None)
    assert summary.get("stop_reason") == stop
    event, = results(caplog)
    assert event["route"] == route
    assert (event["requested_images"], event["response_images"]) == (count, len(expected))
    assert (event["http_status"], event["error_code"]) == (status, code)
    assert event["transport"] == ("sse" if stream and expected else "json")
    assert event["outcome"] == ("failed" if error else "partial" if stop else "complete")
    if error:
        assert event["request_stage"] == "dispatch"
    assert "private" not in caplog.text


@pytest.mark.parametrize("success", [True, False])
def test_second_submit_failure(make_dispatcher, monkeypatch, caplog, success):
    caplog.set_level("INFO", logger="uvicorn.error")
    calls = []
    submit_error = RuntimeError("private submit error")

    def run(identifier, _):
        calls.append(identifier)
        if success:
            return [image("red", False)]
        raise dispatch.SuperResolutionError("private failure")

    dispatcher = make_dispatcher(accounts(3), run)
    queued = controlled_futures(monkeypatch, dispatcher, False, submit_error)
    if success:
        assert dispatcher.generate(payload(3)) == [image("red", False)]
    else:
        with pytest.raises(RuntimeError, match="No image worker succeeded") as caught:
            dispatcher.generate(payload(3))
        assert caught.value.__cause__ is submit_error
    assert len(queued) == 2 and queued[1].run_test_worker() == []
    assert calls == ["0"]
    assert admission(caplog)["stop_reason"] == ("submit_failed" if success else MIXED)
    assert dispatcher.active_count == dispatcher.activity()["active_image_requests"] == 0
