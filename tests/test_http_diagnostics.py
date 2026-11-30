"""Offline checks of evidence that has to survive worker exit."""
import json
import signal
import subprocess
import sys
from types import SimpleNamespace

from cgimg import http_diagnostics as diag, http_managed_usage as usage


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
