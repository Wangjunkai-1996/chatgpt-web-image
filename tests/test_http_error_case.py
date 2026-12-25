"""Cases assembled from synthetic archived records, including delayed worker forwards."""
import json
from types import SimpleNamespace

import pytest

from cgimg import http_diagnostics as diag
from cgimg.http_error_archive import ImageCase, bind_case
from cgimg.http_error_report import main, report
from cgimg.http_event_log import image_event_log, retain_image_event
from cgimg.http_image_evidence import attribution
from tests.test_http_error_report import RID, event, write

CASE = "a" * 32
FIRST, SECOND = "1" * 32, "2" * 32


def test_explain_timeout_uses_only_matching_attempt_and_distinguishes_task_hints(tmp_path):
    observed = "2026-12-13T04:59:59.000+00:00"
    failure = event("a", 0, "image_worker_failure", attempt_id=SECOND, stage="poll",
                    terminal_reason="result_poll_timeout", code="upstream_timeout", observed_at=observed,
                    upstream={"saw_done": True, "tool_invoked": True, "moderation_blocked": False},
                    poll={"reads": 8, "matched_reads": 7, "turn": "matched", "status": "in_progress",
                          "task_error_seen": True, "accepted": 0, "recovery": "read_error", "changes": [
                              {"source": "recovery", "read_error": "upstream_timeout", "recovery": "read_error",
                               "at_ms": 379, "last_ms": 379, "count": 1},
                          ]},
                    frames=[["http_upstream.py", "outputs", 192]], revision="a" * 40)
    failure["attribution"] = attribution(failure)
    write(tmp_path / "errors.jsonl",
          event("a", 0, "image_worker_timing", attempt_id=SECOND, outcome="worker_failed",
                timing_ms={"worker": 135000, "stage_stream": 18375, "stage_poll": 115000, "result_recovery": 379}),
          failure,
          event("a", 0, "image_worker_failure", stage="identity", code="upstream_401",
                observed_at="2026-12-13T04:57:45.000+00:00", attempt_id=FIRST, pre_submission_rejected=True),
          event("a", 0, "image_worker_timing", attempt_id=FIRST, outcome="worker_failed", timing_ms={"worker": 17}),
          event("a", 0, "image_request_admission", stop_reason="result_poll_timeout",
                initial_wait_ms=0, continuation_wait_ms=0),
          event("a", 0, "image_admission_reselection", rejected={"auth_invalid": 1}, retry_attempts=1),
          event("a", 0, "image_request_result", outcome="failed", route="generate", model="gpt-image-2",
                requested_images=1, response_images=0, duration_ms=135000, http_status=502,
                error_code="image_request_timeout", request_stage="dispatch"))
    diagnosis = report(tmp_path, case_id=CASE)["diagnosis"]
    assert diagnosis["reason"] == "poll_last_seen_in_progress" and "轮询超时" in diagnosis["conclusion"]
    assert any("其他轮次" in s for s in diagnosis["limits"])
    assert any("上游排队" in s for s in diagnosis["limits"])
    assert diagnosis["dispatch"]["initial_wait_ms"] == diagnosis["dispatch"]["continuation_wait_ms"] == 0
    assert diagnosis["dispatch"]["rejected"] == {"auth_invalid": 1}
    assert diagnosis["delivery"]["duration_ms"] == 135000 and diagnosis["delivery"]["response_images"] == 0
    assert not diagnosis["poll_retries"]
    early, late = diagnosis["failures"]
    assert early["pre_submission_rejected"] and early["timing_ms"] == {"worker": 17}
    assert diagnosis["first_issue_at"] == early["at"] == "2026-12-13T04:57:45.000+00:00"
    assert late["at"] == observed and late["revision"] == "a" * 40
    assert late["timing_ms"]["stage_stream"] == 18375 and late["timing_ms"]["result_recovery"] == 379
    assert late["location"] == ["http_upstream.py", "outputs", 192]
    assert late["poll"]["matched_reads"] == 7 and late["poll"]["recovery"] == "read_error"
    assert late["poll"]["recovery_errors"] == [{"read_error": "upstream_timeout", "at_ms": 379}]


def test_unverified_poll_and_missing_timings_are_not_inferred_by_proximity(tmp_path):
    write(tmp_path / "errors.jsonl",
          event("a", 0, "image_poll_retry", code="upstream_5xx", http_status=502),
          event("a", 0, "image_worker_timing", outcome="worker_failed", timing_ms={"worker": 33}),
          event("a", 0, "image_worker_failure", attribution="poll_turn_unverified", stage="poll",
                poll={"reads": 2, "turn": "wrong_conversation", "task_image_seen": True}))
    diagnosis = report(tmp_path, case_id=CASE)["diagnosis"]
    assert diagnosis["outcome"] == "no_result" and "未匹配" in diagnosis["conclusion"]
    assert "timing_ms" not in diagnosis["failures"][0]
    assert any("缺少尝试标识" in s for s in diagnosis["limits"])
    assert any("仍在处理" in s for s in diagnosis["limits"])
    assert diagnosis["poll_retries"][0]["http_status"] == 502


@pytest.mark.parametrize("upstream, expected", [
    ({"stream_error_code": "internal_error", "stream_error_type": "server_error"},
     ("事件流错误子码为 internal_error", "事件流错误类型为 server_error")),
    ({}, ("轮询和事件流均未采集到可识别的错误子码或类型",)),
])
def test_confirmed_turn_report_explains_stream_evidence_or_its_absence(tmp_path, upstream, expected):
    reason = "image_upstream_turn_error"
    write(tmp_path / "errors.jsonl",
          event("a", 2, "image_worker_failure", attempt_id=FIRST, stage="identity", code="upstream_401",
                pre_submission_rejected=True, upstream={"stream_error_code": "timeout"}),
          event("a", 1, "image_worker_failure", attempt_id=SECOND, stage="poll", code=reason,
                upstream=upstream, poll={"turn_check": "confirmed", "notice_hint": "unknown"}),
          event("a", 0, "image_request_result", outcome="failed", http_status=502, error_code=reason))
    diagnosis = report(tmp_path, case_id=CASE)["diagnosis"]
    assert diagnosis["reason"] == reason
    assert all(message in diagnosis["conclusion"] for message in expected)
    assert "文案未命中已知类别" in diagnosis["conclusion"]
    assert "timeout" not in diagnosis["conclusion"]


@pytest.mark.parametrize("stage, reason, message", [
    ("response", "response_failed", "构造响应"),
    ("validate", "invalid_request", "请求校验"),
    ("edit_upload", "invalid_request", "接收或校验阶段失败"),
])
def test_request_stage_overrides_prior_attempt(tmp_path, stage, reason, message):
    write(tmp_path / "errors.jsonl", event("a", 1, "image_worker_failure", code="upstream_401"),
          event("a", 0, "image_request_result", outcome="failed", request_stage=stage,
                error_code="invalid_request" if stage != "response" else "image_generation_failed"))
    diagnosis = report(tmp_path, case_id=CASE)["diagnosis"]
    assert diagnosis["reason"] == reason and message in diagnosis["conclusion"]
    assert diagnosis["failures"][0]["code"] == "upstream_401"


@pytest.mark.parametrize("code, status, field, expected", [
    ("invalid_request", 400, "n", "图片编辑参数校验失败"),
    ("invalid_request", 400, "style", "图片编辑参数校验失败"),
    ("invalid_request", 400, "image", "参考图接收或校验失败"),
    ("image_upload_too_large", 413, None, "接收或校验阶段失败"),
    ("image_request_timeout", 504, None, "请求超时"),
])
def test_edit_upload_diagnosis_distinguishes_options_and_reference_files(tmp_path, code, status, field, expected):
    write(tmp_path / "errors.jsonl", event("a", 0, "image_request_result", outcome="failed", route="edit",
                                          request_stage="edit_upload", error_code=code, http_status=status,
                                          error_param=field))
    diagnosis = report(tmp_path, case_id=CASE)["diagnosis"]
    assert diagnosis["reason"] == code and expected in diagnosis["conclusion"]


@pytest.mark.parametrize("poll, expected, message", [
    ({"refusal_seen": True}, "upstream_refusal", "拒绝回复"),
    ({"policy_match": True}, "content_policy_violation", "明确的审核信号"),
])
def test_refusal_and_explicit_policy_evidence_stay_distinct(tmp_path, poll, expected, message):
    failure = event("a", 1, "image_worker_failure", code="content_policy_violation", stage="poll", poll=poll)
    failure["attribution"] = attribution(failure)
    write(tmp_path / "errors.jsonl", failure,
          event("a", 0, "image_request_admission", stop_reason="content_policy_violation"),
          event("a", 0, "image_request_result", outcome="failed", error_code="content_policy_violation"))
    diagnosis = report(tmp_path, case_id=CASE)["diagnosis"]
    assert diagnosis["reason"] == expected and message in diagnosis["conclusion"]
    assert any("不能证明" in s for s in diagnosis["limits"]) == ("refusal_seen" in poll)


def test_http_422_is_attributed_to_the_reporting_layer(tmp_path):
    write(tmp_path / "errors.jsonl",
          event("a", 0, "image_worker_failure", code="upstream_http_error", http_status=422, stage="generate"),
          event("a", 0, "image_request_result", outcome="failed", http_status=502, error_code="image_generation_failed"),
          event("b", 0, "image_request_result", outcome="failed", http_status=422,
                error_code="image_local_file_required", error_param="prompt"))
    first = report(tmp_path, case_id=CASE)["diagnosis"]
    second = report(tmp_path, case_id="b" * 32)["diagnosis"]
    assert first["reason"] == "upstream_http_422"
    assert "上游返回 HTTP 422" in first["conclusion"] and first["delivery"]["http_status"] == 502
    assert "本地文件" in second["conclusion"] and second["delivery"]["error_param"] == "prompt"


@pytest.mark.parametrize("lease, code, status, public_error, flag", [
    ("auth_rejected", "upstream_401", 401, "image_auth_unavailable", "pre_submission_rejected"),
    ("quota_rejected", "quota_exhausted", 429, "image_upstream_quota_exhausted", "rejected_at_submission"),
])
def test_confirmed_business_error_survives_lack_of_replacement(tmp_path, lease, code, status, public_error, flag):
    case = ImageCase()
    work = SimpleNamespace(purpose="generate", image_lease=lease, image_outcome="worker_failed")
    with image_event_log(str(tmp_path)), bind_case(case):
        with diag.channel(work):
            diag.capture(work, None, stage="generate", code=code, status=status)
            diag.failure({}, "worker_failed", work)
        retain_image_event({"event": "image_request_admission", "stop_reason": "no_eligible_accounts",
                            "excluded_rows": {"pre_submission_rejected": 1}})
        diag.image_request_result("generate", 1, 0, 502, "json", public_error, 2, None, stage="dispatch")
    assert report(tmp_path)["issues"][0]["reason"] == public_error
    diagnosis = report(tmp_path, case_id=case.id)["diagnosis"]
    assert diagnosis["dispatch"]["stop_reason"] == "no_eligible_accounts"
    assert diagnosis["dispatch"]["excluded_rows"] == {"pre_submission_rejected": 1}
    failure, = diagnosis["failures"]
    assert failure[flag] is True and failure["http_status"] == status
    assert set(failure) & {"pre_submission_rejected", "rejected_at_submission"} == {flag}


def test_gateway_lookup_returns_distinct_cases_and_handles_missing_requests(tmp_path, capsys):
    write(tmp_path / "errors.jsonl.1", event("b", 3, "image_poll_retry", code="upstream_5xx"))
    write(tmp_path / "errors.jsonl", event("a", 1, "image_request_result", outcome="partial"),
          event("b", 1, "image_request_result", outcome="complete"))
    for rid, keys in ((RID.upper(), [CASE, "b" * 32]), (RID.replace("7", "4"), [])):
        main(["--directory", str(tmp_path), "--request", rid])
        assert json.loads(capsys.readouterr().out)["case_ids"] == keys
    assert report(tmp_path, case_id="c" * 32)["diagnosis"] is None
    with pytest.raises(SystemExit):
        main(["--directory", str(tmp_path), "--request", "bad"])
