"""Verify early-stop diagnostics without changing delivery of completed images."""
import json

import pytest

from cgimg.http_capacity import CapacityError, PreSubmissionRejection, RequestDeadlineExceeded
from cgimg.http_error_archive import ImageCase, bind_case
from cgimg.http_event_log import image_event_log, safe_record
from cgimg.http_image_trace import ImageResultError
from tests.test_http_dispatch import accounts, image, make_dispatcher, payload


def admission(caplog):
    event, = [json.loads(record.getMessage()) for record in caplog.records
              if record.getMessage().startswith('{"event":"image_request_admission"')]
    return event


@pytest.mark.parametrize("failures, expected", [
    ({}, None),
    ({"1": ImageResultError("result_poll_timeout")}, "result_poll_timeout"),
    ({"1": ImageResultError("private reason")}, "worker_failed"),
    ({"1": RequestDeadlineExceeded("private detail")}, "request_deadline"),
    ({"1": ImageResultError("content_policy_violation"), "2": RuntimeError("private detail")}, "mixed_worker_errors"),
])
def test_batch_reports_only_known_reasons(make_dispatcher, caplog, failures, expected):
    def run(identifier, _):
        if identifier in failures:
            raise failures[identifier]
        return image(identifier)

    caplog.set_level("INFO", logger="uvicorn.error")
    dispatcher = make_dispatcher(accounts(3), run)
    results = dispatcher.generate(payload(3))
    assert {item["b64_json"] for item in results} == {"0", "1", "2"} - failures.keys()
    assert admission(caplog).get("stop_reason") == expected
    assert "private" not in caplog.text


def test_continuation_without_capacity_preserves_first_image(make_dispatcher, caplog):
    rows = accounts(1)

    def run(identifier, _):
        rows.clear()
        return image(identifier)

    caplog.set_level("INFO", logger="uvicorn.error")
    dispatcher = make_dispatcher(rows, run, batch_concurrency=1)
    assert dispatcher.generate(payload(2)) == image("0")
    assert admission(caplog)["stop_reason"] == "no_eligible_accounts"


@pytest.mark.parametrize("scenario", ["rejected", "partial", "quota_rejected"])
def test_archive_keeps_one_capacity_snapshot_per_stop(tmp_path, make_dispatcher, scenario):
    rows = accounts(1)

    def run(identifier, _):
        if scenario == "quota_rejected":
            raise PreSubmissionRejection("quota_zero")
        rows[0].pop("access_token")
        return image(identifier)

    dispatcher = make_dispatcher(rows, run, batch_concurrency=1)
    with image_event_log(str(tmp_path)), bind_case(ImageCase()):
        if scenario == "rejected":
            rows[0].pop("access_token")
            with pytest.raises(CapacityError) as caught:
                dispatcher.generate(payload())
            caught.value.log_rejection(None)
        elif scenario == "quota_rejected":
            with pytest.raises(ImageResultError) as caught:
                dispatcher.generate(payload())
            assert caught.value.reason == "upstream_quota_exhausted"
        else:
            assert dispatcher.generate(payload(2)) == image("0")
    archive = (tmp_path / "errors.jsonl").read_text()
    assert "example.test" not in archive and "token-0" not in archive
    snapshot, = [row for row in map(json.loads, archive.splitlines()) if "excluded_rows" in row]
    assert snapshot["event"] == ("image_admission_rejected" if scenario == "rejected" else "image_request_admission")
    reason = "pre_submission_rejected" if scenario == "quota_rejected" else "missing_token"
    assert snapshot["excluded_rows"] == {reason: 1}
    assert snapshot["candidate_rows"] == 1 and snapshot["eligible_rows"] == 0
    assert snapshot["active_workers"] == 0 and snapshot["max_workers"] == 4


def test_capacity_fields_reject_unknown_reasons_and_invalid_counts():
    row = safe_record({"event": "image_admission_rejected", "configured_rows": 5, "candidate_rows": False,
                       "active_workers": -1, "eligible_rows": "private", "positive_quota_rows": 2,
                       "excluded_rows": {"quota_zero": 2, "private": 3, "maintenance_lease": True,
                                         "quota_stale": -1, "upstream_rate_limited": 1, "quota_unknown": "private"}})
    assert row == {"event": "image_admission_rejected", "configured_rows": 5, "positive_quota_rows": 2,
                   "excluded_rows": {"quota_zero": 2, "upstream_rate_limited": 1}}


@pytest.mark.parametrize("width, available, success, reason", [
    (1, 5, "0", "reselection_exhausted"),
    (2, 3, "2", "replacement_shortfall"),
])
def test_incomplete_reselection(make_dispatcher, caplog, width, available, success, reason):
    def run(identifier, _):
        if identifier == success:
            return image(identifier)
        raise PreSubmissionRejection("lease_conflict")

    caplog.set_level("INFO", logger="uvicorn.error")
    dispatcher = make_dispatcher(accounts(available), run, batch_concurrency=width)
    assert dispatcher.generate(payload(2)) == image(success)
    assert admission(caplog)["stop_reason"] == reason
