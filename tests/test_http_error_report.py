"""Exercise the read-only review command against synthetic, rotated archives."""
from datetime import UTC, datetime, timedelta
import json

import pytest

from cgimg.http_error_report import main, report

NOW = datetime(2026, 12, 13, 5, tzinfo=UTC)
RID = "70f719c3-f06d-4f60-b06d-4f69c9c670fc"


def event(case, hours, name, **details):
    at = (NOW - timedelta(hours=hours)).isoformat(timespec="milliseconds")
    return {"case_id": case * 32, "at": at, "event": name, "sub2api_request_id": RID, **details}


def write(path, *rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def test_summary_counts_cases_by_terminal_time_and_includes_earlier_evidence(tmp_path):
    failure = event("a", 26, "image_worker_failure", stage="poll", code="upstream_timeout",
                    attribution="poll_no_terminal_result")
    write(tmp_path / "errors.jsonl.9", failure,
          event("b", 25, "image_request_result", outcome="failed", error_code="invalid_request"))
    write(tmp_path / "errors.jsonl.1", failure,
          event("a", 23, "image_request_admission", stop_reason="result_poll_timeout"),
          event("a", 23, "image_request_result", outcome="failed", error_code="image_request_timeout"))
    write(tmp_path / "errors.jsonl",
          event("b", 1, "image_worker_timing", outcome="worker_failed"),
          event("c", 2, "image_request_admission", stop_reason="no_eligible_accounts"),
          event("c", 2, "image_request_result", outcome="partial"),
          event("d", 3, "image_poll_retry", code="upstream_5xx"),
          event("d", 1, "image_request_result", outcome="complete"),
          event("e", 4, "image_worker_failure", stage="poll", code="upstream_timeout",
                attribution="poll_no_terminal_result"))
    summary = report(tmp_path, now=NOW)
    assert summary["totals"] == {"failed": 1, "partial": 1, "recovered": 1, "no_result": 1}
    assert summary["issues"][0] == {"reason": "poll_no_terminal_result", "count": 2, "affected": 1,
                                    "outcomes": {"failed": 1, "no_result": 1}, "case_id": "a" * 32}
    assert {item["reason"] for item in summary["issues"]} == {
        "no_eligible_accounts", "poll_no_terminal_result", "upstream_5xx",
    }
    assert summary["archive"]["files"] == 3 and summary["archive"]["skipped_lines"] == 0
    assert datetime.fromisoformat(summary["archive"]["first_at"]) == NOW - timedelta(hours=26)
    assert datetime.fromisoformat(summary["archive"]["last_at"]) == NOW - timedelta(hours=1)
    assert report(tmp_path, now=NOW, hours=168)["totals"]["failed"] == 2


def test_repeated_recoveries_do_not_outrank_failed_delivery(tmp_path):
    write(tmp_path / "errors.jsonl",
          event("f", 4, "image_request_result", outcome="failed", error_code="invalid_request"),
          *(row for key in ("a", "b", "c") for row in (
              event(key, 3, "image_admission_reselection", rejected={"quota_stale": 1}),
              event(key, 2, "image_request_result", outcome="complete"))))
    issues = report(tmp_path, now=NOW)["issues"]
    assert [(item["reason"], item["affected"], item["count"]) for item in issues] == [
        ("invalid_request", 1, 1), ("quota_stale", 0, 3),
    ]


def test_case_search_reads_all_files_in_order_and_rechecks_private_fields(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CGIMG_IMAGE_EVENT_LOG_DIR", str(tmp_path))
    write(tmp_path / "errors.jsonl.1",
          event("a", 80, "image_worker_failure", code="upstream_timeout", prompt="private prompt",
                poll={"reads": 3, "raw": "private text"}))
    write(tmp_path / "errors.jsonl", event("a", 79, "image_request_result", outcome="failed"),
          event("b", 1, "image_request_result", outcome="partial"),
          event("x", 1, "image_request_result", outcome="failed"))
    with (tmp_path / "errors.jsonl").open("ab") as stream:
        stream.write(b'null\n{"at":"invalid"}\n\xff\n{"partial":')
    main(["--case", "a" * 32])
    output = capsys.readouterr().out
    assert "private" not in output
    result = json.loads(output)
    assert result["archive"]["skipped_lines"] == 5
    assert [row["event"] for row in result["events"]] == ["image_worker_failure", "image_request_result"]
    assert result["events"][0]["poll"] == {"reads": 3}
    assert report(tmp_path, case_id="c" * 32)["events"] == []


def test_empty_summary_and_explicit_directory(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CGIMG_IMAGE_EVENT_LOG_DIR", "")
    main(["--directory", str(tmp_path), "--hours", "168"])
    result = json.loads(capsys.readouterr().out)
    assert result["issues"] == [] and sum(result["totals"].values()) == 0
    assert result["archive"] == {"files": 0, "skipped_lines": 0, "first_at": None, "last_at": None}


@pytest.mark.parametrize("args", [["--case", "private"], ["--hours", "0"], ["--hours", "1000000000"],
                                 ["--hours", "1", "--case", "a" * 32]])
def test_cli_rejects_bad_filters(tmp_path, args):
    with pytest.raises(SystemExit) as exc:
        main(["--directory", str(tmp_path), *args])
    assert exc.value.code == 2
