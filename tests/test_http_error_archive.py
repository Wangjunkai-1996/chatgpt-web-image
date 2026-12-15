"""End-to-end collection using the real request and executor scopes, with offline workers."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier, Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from cgimg import http_diagnostics as diag, http_event_log
from cgimg.http_api import create_app
from cgimg.http_dispatch import Dispatcher
from cgimg.http_error_archive import ImageCase, bind_case
from cgimg.http_error_report import report
from cgimg.http_image_trace import ImageResultError, REQUEST_ID_HEADER
from tests.test_http_api import HEADERS, KEY
from tests.test_http_dispatch import accounts

PATH = "/v2/images/generations"
RID = "70f719c3-f06d-4f60-b06d-4f69c9c670fc"


@pytest.mark.parametrize("header", [RID, "untrusted"])
def test_workers_archive_immediately_without_joining_concurrent_requests(tmp_path, monkeypatch, header):
    directory = tmp_path / "events"
    monkeypatch.setenv("CGIMG_IMAGE_EVENT_LOG_DIR", str(directory))
    both, resume = Barrier(3, timeout=5), Event()

    def run(_, payload):
        work = SimpleNamespace(purpose="generate", sub2api_request_id=payload._sub2api_request_id)
        with diag.channel(work):
            diag.capture(work, RuntimeError("private reply"), stage="poll", code="no_image",
                         terminal_reason=payload.prompt)
            diag.failure({}, "no_image", work)
        both.wait()
        assert resume.wait(5)
        raise ImageResultError(payload.prompt)

    app = create_app(KEY)
    dispatcher = Dispatcher(2, load_accounts=lambda: accounts(2), run_image=run)
    app.state.generate = dispatcher.generate
    try:
        with TestClient(app) as client, ThreadPoolExecutor(2) as pool:
            tasks = [pool.submit(client.post, PATH, headers={**HEADERS, REQUEST_ID_HEADER: header},
                                 json={"prompt": reason}) for reason in ("content_policy_violation", "result_poll_timeout")]
            try:
                both.wait()
                assert report(directory)["totals"]["no_result"] == 2
            finally:
                resume.set()
            assert [task.result(timeout=5).status_code for task in tasks] == [400, 502]
    finally:
        dispatcher.close()
    summary = report(directory)
    assert summary["totals"] == {"failed": 2, "partial": 0, "recovered": 0, "no_result": 0}
    assert len(summary["issues"]) == 2
    for issue in summary["issues"]:
        rows = report(directory, case_id=issue["case_id"])["events"]
        failure, admission, attempts, result = rows
        assert failure["terminal_reason"] == admission["stop_reason"]
        assert failure["model"] == result["model"] == "gpt-image-2"
        assert attempts["initial_attempts"] == 1
        assert result["error_code"] == failure["code"]
        assert all(row.get("sub2api_request_id") == (RID if header == RID else None) for row in rows)
        assert "private" not in json.dumps(rows)


def test_clean_success_excluded_and_retry_history_survives_restart(tmp_path, monkeypatch):
    directory = tmp_path / "events"
    monkeypatch.setenv("CGIMG_IMAGE_EVENT_LOG_DIR", str(directory))
    app = create_app(KEY)

    def run(payload):
        http_event_log.retain_image_event({"event": "image_worker_timing", "outcome": "success",
                                          "timing_ms": {"worker": 27, "private": 2}})
        if payload.prompt == "retry":
            diag.poll_retry(SimpleNamespace(), "upstream_5xx", 502)
        return [{"b64_json": "private-image"}]

    app.state.generate = run
    with TestClient(app) as client:
        assert client.post(PATH, json={"prompt": "private"}, headers=HEADERS).status_code == 200
        assert report(directory)["archive"]["files"] == 0
        assert client.post(PATH, json={"prompt": "retry"}, headers=HEADERS).status_code == 200
        assert client.post(PATH, json={"prompt": "private", "n": 2}, headers=HEADERS).status_code == 200
    with TestClient(create_app(KEY)) as client:
        assert client.post(PATH, json={"prompt": "private", "size": "bad"}, headers=HEADERS).status_code == 400
        assert client.post("/v2/images/edits", json={}, headers=HEADERS).status_code == 400
        assert client.post(PATH, json={"prompt": "private"}).status_code == 401
    summary = report(directory)
    assert summary["totals"] == {"failed": 2, "partial": 1, "recovered": 1, "no_result": 0}
    records = (directory / "errors.jsonl").read_text()
    assert "private" not in records
    rows = list(map(json.loads, records.splitlines()))
    assert rows[0]["timing_ms"] == {"worker": 27}
    assert rows[1]["event"] == "image_poll_retry"
    assert rows[2]["outcome"] == "complete"
    assert rows[-2]["event"] == "image_edit_upload_timing" and rows[-2]["case_id"] == rows[-1]["case_id"]


def test_error_rotation_is_independent_and_filters_nested_values(tmp_path, monkeypatch):
    monkeypatch.setattr(http_event_log, "_MAX_BYTES", 200)
    with http_event_log.image_event_log(str(tmp_path)):
        for _ in range(14):
            with bind_case(ImageCase()):
                http_event_log.retain_image_event({"event": "image_worker_failure", "code": "private",
                                                  "attribution": "private", "upstream": {"saw_done": "private"},
                                                  "poll": {"turn": "matched", "reply": "private"}})
        for _ in range(20):
            with bind_case(ImageCase()):
                http_event_log.retain_image_event({"event": "image_request_result", "outcome": "complete"})
    assert len(list(tmp_path.glob("errors.jsonl*"))) == 10
    assert report(tmp_path)["totals"]["no_result"] == 10
    assert "private" not in (tmp_path / "errors.jsonl").read_text()


def test_channel_links_attempts_without_mistaking_an_early_rejection_for_a_timeout(tmp_path, monkeypatch):
    case = ImageCase()
    stamps = [f"2025-01-01T00:00:00.00{i}+00:00" for i in range(3)]
    monkeypatch.setattr(diag, "_observed_at", iter(stamps).__next__)
    parent = SimpleNamespace(purpose="generate", image_route="generate", image_format="png",
                             image_upscale="disabled", image_lease="auth_rejected", image_outcome="lease_revoked")
    changes = [
        {"source": "task", "task": "queued", "at_ms": 10, "last_ms": 20, "count": 2},
        {"source": "turn", "read_error": "upstream_http_error", "http_status": 502,
         "at_ms": 30, "last_ms": 30, "count": 1},
        {"source": "turn", "turn": "matched", "status": "in_progress", "at_ms": 40, "last_ms": 50, "count": 2},
    ]
    with http_event_log.image_event_log(str(tmp_path)), bind_case(case):
        with diag.channel(parent):
            child = SimpleNamespace(purpose="generate", diagnostic_fd=parent.diagnostic_fd, diagnostic_child=True)
            diag.capture(child, None, stage="identity", code="upstream_401", status=401)
            diag.failure({}, "worker_failed", child)
        parent = SimpleNamespace(purpose="generate", image_route="generate", image_format="png",
                                 image_upscale="disabled", image_lease="released", image_outcome="worker_failed")
        with diag.channel(parent):
            child = SimpleNamespace(purpose="generate", diagnostic_fd=parent.diagnostic_fd, diagnostic_child=True)
            diag.poll_retry(child, "upstream_5xx", 502)
            child.poll_evidence = {"reads": 2, "matched_reads": 2, "status": "in_progress",
                                   "changes": [dict(change, reply="private") for change in changes]}
            diag.checkpoint_poll(child)
            diag.capture(child, TimeoutError("private"), stage="poll", code="upstream_timeout",
                         terminal_reason="result_poll_timeout")
            diag.failure({}, "worker_failed", parent)

    raw = (tmp_path / "errors.jsonl").read_text()
    assert "private" not in raw
    rejected, first_timing, retry, failure, second_timing = map(json.loads, raw.splitlines())
    assert rejected["attempt_id"] == first_timing["attempt_id"] != retry["attempt_id"]
    assert retry["attempt_id"] == failure["attempt_id"] == second_timing["attempt_id"]
    assert rejected["pre_submission_rejected"] is first_timing["pre_submission_rejected"] is True
    assert all("pre_submission_rejected" not in row for row in (retry, failure, second_timing))
    assert failure["poll"]["changes"] == changes and failure["exception"] == "TimeoutError"
    assert report(tmp_path)["issues"][0]["reason"] == "poll_last_seen_in_progress"
    rows = report(tmp_path, case_id=case.id)["events"]
    assert [row["observed_at"] for row in rows if "observed_at" in row] == stamps
    assert next(row for row in rows if row.get("exception"))["poll"]["changes"] == changes


def test_archive_and_offline_review_filter_untrusted_source_locations_and_poll_changes(tmp_path):
    case = ImageCase()
    frame = ["http_upstream.py", "poll_result", 128]
    recovery = {"source": "recovery", "recovery": "no_url", "at_ms": 1, "last_ms": 2, "count": 1}
    entry = {
        "event": "image_worker_failure", "code": "worker_failed", "attempt_id": "private",
        "observed_at": "2025-02-31T12:00:00.000+00:00", "pre_submission_rejected": 1,
        "exception": "RuntimeError", "cause": "private",
        "frames": [frame, ["/private/http_api.py", "get", 2], ["private.py", "get", 3],
                   ["conversation.py", "private()", 5], ["http_api.py", "get", True]],
        "poll": {"changes": [dict(recovery, url="private", task="running"), dict(recovery, count=0),
                             dict(recovery, source="private"), dict(recovery, at_ms=3), {"private": True}]},
    }
    with http_event_log.image_event_log(str(tmp_path)), bind_case(case):
        http_event_log.retain_image_event(entry)
    persisted = json.loads((tmp_path / "errors.jsonl").read_text())
    legacy = dict(entry, case_id=case.id, at=persisted["at"])
    (tmp_path / "errors.jsonl.1").write_text(json.dumps(legacy) + "\n")
    rows = report(tmp_path, case_id=case.id)["events"]
    assert len(rows) == 2
    for row in [persisted, *rows]:
        assert row["exception"] == "RuntimeError" and row["cause"] == "unknown"
        assert row["frames"] == [frame] and row["poll"] == {"changes": [recovery]}
        assert not {"attempt_id", "pre_submission_rejected", "observed_at"}.intersection(row)
        assert "private" not in json.dumps(row)
