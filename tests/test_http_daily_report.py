"""Private event aggregation across day boundaries and file rotation."""
from datetime import datetime, timedelta
import json

import pytest

from cgimg.http_daily_report import BEIJING, main, report

END = datetime(2026, 12, 25, tzinfo=BEIJING)
START = END - timedelta(days=1)


def result(at=START, **fields):
    return {"event": "image_request_result", "at": at.isoformat(), "route": "generate",
            "requested_images": 1, "response_images": 1, "outcome": "complete",
            "duration_ms": 100, "http_status": 200, "prompt": "private text", "case_id": "a" * 32, **fields}


def test_aggregate_rotations_and_outcomes_without_identifiers(tmp_path):
    before = [result(START - timedelta(seconds=1)), result(),
              result(route="edit", requested_images=2, outcome="partial", duration_ms=215),
              result(route="edit", requested_images=None, response_images=0, outcome="failed",
                     duration_ms=20, http_status=429, error_code="server_busy")]
    (tmp_path / "events.jsonl.1").write_text("".join(json.dumps(row) + "\n" for row in before))
    rows = [result(END), result(outcome="failed", http_status=503, error_code="private text",
                                response_images=0, duration_ms=10),
            {"at": "2026-12-23T16:00:00+00:00", "event": "image_worker_settlement_failed"},
            {"at": START.isoformat(), "event": "image_poll_retry", "stage": "stream", "code": "upstream_timeout"},
            result(duration_ms=None), result(response_images=-1), result(route="private text")]
    (tmp_path / "events.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows) + "{")
    data = report(tmp_path, end=END)
    assert data["archive"]["skipped_lines"] == 4 and not data["archive"]["starts_late"]
    assert data["overall"] == {
        "requests": 4, "complete": 1, "partial": 1, "failed": 2, "complete_rate": .25,
        "requested_images": 4, "response_images": 2, "image_rate": .5, "p95_ms": 215, "p99_ms": 215,
        "status": {200: 2, 429: 1, 503: 1}, "errors": {"server_busy": 1},
    }
    assert data["groups"]["edit_multi"]["partial"] == 1
    assert data["groups"]["generate_single"]["requests"] == 2
    assert data["groups"]["edit_unknown"]["image_rate"] is None
    assert data["incidents"] == {"image_worker_settlement_failed": 1, "stream_timeout_retries": 1}
    assert "private" not in repr(data) and "a" * 32 not in repr(data)


def test_percentiles_use_nearest_rank_and_flag_truncated_history(tmp_path):
    rows = [result(START + timedelta(seconds=i), duration_ms=i) for i in range(1, 101)]
    path = tmp_path / "events.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    (tmp_path / "events.jsonl.1").hardlink_to(path)
    data = report(tmp_path, end=END)
    assert data["archive"]["starts_late"] and data["archive"]["files"] == 1
    assert data["overall"]["requests"] == 100
    assert data["overall"]["p95_ms"] == 95 and data["overall"]["p99_ms"] == 99


def test_cli_empty_and_missing_archive(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CGIMG_IMAGE_EVENT_LOG_DIR", str(tmp_path))
    with pytest.raises(SystemExit):
        main(["--hours", "24"])
    (tmp_path / "events.jsonl").touch()
    main(["--yesterday"])
    data = json.loads(capsys.readouterr().out)
    assert data["start"].endswith("T00:00:00+08:00")
    assert data["archive"]["starts_late"] and data["overall"]["complete_rate"] is None
    assert data["overall"]["p99_ms"] is None
