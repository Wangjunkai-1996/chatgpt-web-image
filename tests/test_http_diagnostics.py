"""Offline checks of evidence that has to survive worker exit."""
from collections import Counter
import json
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from cgimg import http_diagnostics as diag, http_managed_usage as usage
from cgimg import http_account_lock_timing as lock_timing
from cgimg.http_account_lock_timing import LOCK_TIMING_OFFSET
from cgimg.http_error_archive import ImageCase, bind_case
from cgimg.http_event_log import image_event_log


def attempt():
    account = {"quota_remaining": 5}
    lease = {"possibly_submitted": True}
    usage.begin(account, lease, 0)
    return account, lease


def test_last_phase_survives_real_signal_exit(caplog):
    work = SimpleNamespace(purpose="generate")
    account, lease = attempt()
    with diag.channel(work) as args:
        script = """
import os, signal
from types import SimpleNamespace
from cgimg import http_diagnostics as diag
work = SimpleNamespace(purpose="generate")
diag.attach(work)
work.poll_evidence = {"reads": 1, "turn": "unmatched"}
diag.checkpoint_poll(work)
work.poll_evidence = {"reads": 2, "prompt": "private"}
diag.checkpoint_poll(work)
diag.enter(work, "download")
os.kill(os.getpid(), signal.SIGKILL)
"""
        result = subprocess.run([sys.executable, "-c", script], timeout=10, **args)
        assert result.returncode == -signal.SIGKILL
        usage.settle(account, lease, "worker_interrupted", work=work, exit_code=result.returncode)
    event, = usage.receipt(account)["recent_usage"]
    record = json.loads(caplog.records[-1].getMessage())
    assert event["charge"] == "unknown" and record["exit_code"] == -signal.SIGKILL
    assert record["id"] == event["diagnostic"]["id"]
    assert (record["stage"], record["code"]) == ("download", "worker_interrupted")
    assert record["poll"] == {"reads": 2} and record["attribution"]


@pytest.mark.parametrize("new_conversation", [False, True])
def test_stream_checkpoint_survives_signal_exit_in_error_archive(tmp_path, new_conversation):
    parent = SimpleNamespace(purpose="generate")
    with image_event_log(str(tmp_path)), bind_case(ImageCase()), diag.channel(parent) as options:
        script = """
import os, signal, sys
from types import SimpleNamespace
from cgimg import http_diagnostics as diag
from cgimg import http_image_trace, http_upstream_transport
from cgimg.http_image_trace import observe_conversation
from cgimg.http_upstream_transport import install_hooks

http_image_trace.time = http_upstream_transport.time = SimpleNamespace(monotonic=lambda: 10.0)

def read(response, hard_cap_secs):
    yield {"file_ids": ["private-output-id"], "raw": {"conversation_id": "private-session-id"}}
    yield {"raw": {"v": {"error": {"code": "internal_error", "type": "server_error", "message": "private-error"}}}}
    if sys.argv[1] == "False":
        os.kill(os.getpid(), signal.SIGKILL)

def events(api, before_read=False):
    if before_read:
        os.kill(os.getpid(), signal.SIGKILL)
    yield from api._iter_sse_payloads_capped(None, 120)

work = SimpleNamespace(purpose="generate")
diag.attach(work)
diag.enter(work, "stream")
session = SimpleNamespace(request=None)
backend = SimpleNamespace(session=session, _stream_picture_conversation=None,
                          _iter_sse_payloads_capped=read)
install_hooks(backend, work)
conversation = SimpleNamespace(conversation_events=events)
with observe_conversation(conversation, work):
    list(conversation.conversation_events(backend))
    list(conversation.conversation_events(backend, before_read=True))
"""
        result = subprocess.run([sys.executable, "-c", script, str(new_conversation)], timeout=10, **options)
        assert result.returncode == -signal.SIGKILL
        account, lease = attempt()
        usage.settle(account, lease, "worker_interrupted", work=parent, exit_code=result.returncode)

    archive = (tmp_path / "errors.jsonl").read_text()
    row = json.loads(archive)
    assert row["stage"] == "stream" and row["code"] == "worker_interrupted"
    evidence = row["upstream"]
    assert evidence["saw_done"] is False
    if new_conversation:
        assert "stream_state" not in evidence and evidence["saw_image_ref"] is False
        assert "stream_error_code" not in evidence
    else:
        assert evidence["stream_state"] == "reading"
        assert evidence["stream_events"] == 2 and evidence["stream_limit_ms"] == 120_000
        assert evidence["stream_error_code"] == "internal_error" and evidence["stream_error_type"] == "server_error"
        assert evidence["saw_image_ref"] is True and evidence["first_ref_ms"] == evidence["last_event_ms"]
    assert "private-" not in archive


def test_early_settlement_reaches_parent_log_once(caplog, monkeypatch):
    parent = SimpleNamespace(purpose="generate")
    account, lease = attempt()
    with diag.channel(parent) as args:
        child = SimpleNamespace(purpose="generate")
        monkeypatch.setenv(diag._FD_ENV, args["env"][diag._FD_ENV])
        diag.attach(child)
        diag.enter(child, "identity")
        issue = SimpleNamespace(code="account_deactivated", stage="identity", status=401)
        usage.note_issue(lease, issue)
        usage.settle(account, lease, "lease_revoked", work=child)
        assert not caplog.records
    event, = usage.receipt(account)["recent_usage"]
    message, = caplog.records
    record = json.loads(message.getMessage())
    assert event["diagnostic"] == {k: record[k] for k in ("id", "stage", "code")}
    assert record["code"] == "account_deactivated" and record["http_status"] == 401


@pytest.mark.parametrize("purpose", ["generate", "maintain"])
def test_completed_worker_lock_timing_survives_signal_exit(purpose, tmp_path, caplog, monkeypatch):
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path))
    monkeypatch.setattr(lock_timing, "_histogram", Counter())
    work = SimpleNamespace(purpose=purpose)
    script = """
import os, signal
from types import SimpleNamespace
from cgimg import http_accounts as store
now = iter((0, 1_000_000, 2_000_000) * 20 + (0, 1_000_000, 81_000_000))
store.time = SimpleNamespace(monotonic_ns=lambda: next(now), time=lambda: 100.125)
for _ in range(20):
    with store._locked(operation='read_managed_lease'):
        pass
with store._locked(operation='read_managed_lease'):
    pass
os.kill(os.getpid(), signal.SIGKILL)
"""
    assert diag._STREAM_OFFSET + diag._STREAM_BYTES <= LOCK_TIMING_OFFSET
    with caplog.at_level("INFO", logger="uvicorn.error"), diag.channel(work) as args:
        fd, = args["pass_fds"]
        diag._write(fd, b"stream", diag._STREAM_OFFSET)
        result = subprocess.run([sys.executable, "-c", script], stderr=subprocess.DEVNULL, timeout=10, **args)
        assert result.returncode == -signal.SIGKILL
        assert diag._read(fd, 6, diag._STREAM_OFFSET) == b"stream"
        assert not caplog.records
        assert not lock_timing.pool_timing_snapshot()["series"]
    event, = [json.loads(row.getMessage()) for row in caplog.records]
    assert event == {"event": "image_account_lock_timing", "operation": "read_managed_lease",
                     "wait_ms": 1, "hold_ms": 80, "lock_acquired_at": "1970-01-01T00:01:40.045+00:00",
                     "lock_released_at": "1970-01-01T00:01:40.125+00:00"}
    snapshot = lock_timing.pool_timing_snapshot()
    wait, hold = snapshot["series"]
    assert wait["phase"] == "lock_wait" and wait["count"] == wait["buckets"][0] == 21
    assert hold["phase"] == "lock_hold" and hold["count"] == 21
    assert hold["buckets"][0] == 20 and hold["buckets"][snapshot["upper_bounds_ms"].index(100)] == 1


def test_worker_timings_and_retry_share_diagnostic_channel(caplog, monkeypatch, tmp_path):
    parent = SimpleNamespace(purpose="generate", image_route="edit", image_format="png",
                             image_upscale="auto", image_outcome="success", image_lease="released",
                             sub2api_request_id="70f719c3-f06d-4f60-b06d-4f69c9c670fc")
    with image_event_log(str(tmp_path)), caplog.at_level("INFO", logger="uvicorn.error"), diag.channel(parent) as args:
        diag.edit_upload_timing(parent.sub2api_request_id, time.monotonic(), 1, 200)
        child = SimpleNamespace(purpose="generate")
        monkeypatch.setenv(diag._FD_ENV, args["env"][diag._FD_ENV])
        monkeypatch.setenv(diag.REQUEST_ID_ENV, parent.sub2api_request_id)
        diag.attach(child)
        diag.poll_retry(child, "upstream_5xx", 502)
        diag.timing(child, "upscale_wait", 0.025)
        diag.timing(child, "upscale", 0.1)
        diag.timing(child, "upscale", 0.05)
        diag.timing(parent, "worker", 2)

    upload, retry, timing = [json.loads(record.getMessage()) for record in caplog.records]
    persisted = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert [row["event"] for row in persisted] == ["image_edit_upload_timing", "image_poll_retry", "image_worker_timing"]
    assert persisted[0]["bytes_read"] == upload["bytes_read"] == 200 and persisted[1]["http_status"] == 502
    assert retry["event"] == "image_poll_retry" and retry["http_status"] == 502
    assert timing["event"] == "image_worker_timing" and timing["outcome"] == "success"
    assert timing["sub2api_request_id"] == retry["sub2api_request_id"] == parent.sub2api_request_id
    assert timing["timing_ms"] == {"upscale_wait": 25, "upscale": 150, "worker": 2000}


def test_poll_summary_survives_parent_settlement_without_exposing_text(tmp_path, caplog):
    parent = SimpleNamespace(purpose="generate", attempt_id="a" * 32)
    with image_event_log(str(tmp_path)), diag.channel(parent):
        child = SimpleNamespace(purpose="generate", diagnostic_fd=parent.diagnostic_fd,
                                poll_evidence={"reads": 2, "turn": "unmatched", "reply": "private"},
                                upstream_evidence={"saw_done": True, "tool_invoked": True, "id": "private"})
        diag.checkpoint_poll(child)
        diag.capture(child, None, stage="poll", code="upstream_timeout", terminal_reason="result_poll_timeout")
        diagnostic, _ = diag.failure({}, "worker_failed", parent)
        assert diag.poll_timeout_after_tool(parent, diagnostic)
        assert diag.result_error(parent).reason == "result_poll_timeout"
    record = json.loads((tmp_path / "events.jsonl").read_text())
    assert record["attempt_id"] == "a" * 32
    assert record["poll"] == {"reads": 2, "turn": "unmatched"}
    assert record["upstream"] == {"saw_done": True, "tool_invoked": True}
    assert record["attribution"] and "private" not in json.dumps(record) + caplog.text


def test_oversized_failure_keeps_adjacent_slots_intact():
    with diag.channel(SimpleNamespace(purpose="generate")) as channel:
        fd, = channel["pass_fds"]
        record = {"frames": ["x" * diag._MAX_FAULT], "terminal_reason": "result_poll_timeout"}
        diag._write(fd, b"preserved", diag._RETRY_OFFSET)
        for offset in (diag._STAGE_BYTES + diag._MAX_FAULT, diag._STAGE_BYTES):
            diag._write_fault(fd, record, offset)
        for offset in (diag._STAGE_BYTES, diag._STAGE_BYTES + diag._MAX_FAULT):
            assert diag._read_record(fd, diag._MAX_FAULT, offset) == {"terminal_reason": "result_poll_timeout"}
        assert diag._read(fd, 9, diag._RETRY_OFFSET) == b"preserved"


def test_worker_failure_and_timing_persist_after_diagnostic_channel_closes(tmp_path):
    directory = tmp_path / "image-events"
    work = SimpleNamespace(purpose="generate", image_route="generate", image_format="png",
                           image_upscale="disabled", image_outcome="worker_failed",
                           image_lease="private lease",
                           sub2api_request_id="70f719c3-f06d-4f60-b06d-4f69c9c670fc")
    account, lease = attempt()
    with image_event_log(str(directory)), diag.channel(work):
        diag.enter(work, "poll")
        diag.timing(work, "worker", 2)
        usage.settle(account, lease, "worker_failed", work=work)
        assert (directory / "events.jsonl").read_text() == ""
    failure, timing = [json.loads(line) for line in (directory / "events.jsonl").read_text().splitlines()]
    assert (failure["event"], failure["stage"], failure["code"]) == (
        "image_worker_failure", "poll", "worker_failed",
    )
    assert timing["event"] == "image_worker_timing" and timing["timing_ms"]["worker"] == 2000
    assert failure["sub2api_request_id"] == timing["sub2api_request_id"] == work.sub2api_request_id
    assert "lease" not in timing


def test_diagnostics_io_failure_allows_worker_and_accounting(monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError("private path")

    monkeypatch.setattr(diag.tempfile, "TemporaryFile", unavailable)
    work = SimpleNamespace(purpose="generate")
    with diag.channel(work) as kwargs:
        assert kwargs == {}
        account, lease = attempt()
        diag.enter(work, "poll")
        diag.capture(work, LookupError("private error"))
        usage.settle(account, lease, "worker_failed", work=work)
    event, = usage.receipt(account)["recent_usage"]
    assert event["diagnostic"]["stage"] == "poll" and event["charge"] == "unknown"


def test_invalid_optional_detail_does_not_hide_usage_or_expose_private_fields():
    account, lease = attempt()
    usage.settle(account, lease, "worker_failed")
    account["recent_usage"][0]["diagnostic"]["extra"] = "private token"
    event, = usage.receipt(account)["recent_usage"]
    assert "diagnostic" not in event
    assert event["code"] == "worker_failed" and event["charge"] == "unknown"


def test_unclassified_exception_id_leads_to_its_original_source(caplog):
    work = SimpleNamespace(purpose="generate")
    account, lease = attempt()

    def decode_result():
        raise LookupError("private response")

    with diag.channel(work):
        diag.enter(work, "stream")
        try:
            try:
                decode_result()
            except LookupError as exc:
                raise RuntimeError("private wrapper") from exc
        except RuntimeError as exc:
            diag.capture(work, exc)
        usage.settle(account, lease, "worker_failed", work=work, exit_code=1)

    event, = usage.receipt(account)["recent_usage"]
    message, = caplog.records
    record = json.loads(message.getMessage())
    assert record["id"] == event["diagnostic"]["id"]
    assert (record["code"], record["exception"], record["cause"]) == ("worker_failed", "RuntimeError", "LookupError")
    filename, function, line = record["frames"][-1]
    assert (filename, function) == ("test_http_diagnostics.py", "decode_result")
    assert line == decode_result.__code__.co_firstlineno + 1
    assert "private" not in caplog.text
