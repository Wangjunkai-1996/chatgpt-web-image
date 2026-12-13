"""Exercise the managed parent with a local child and synthetic work only."""
from concurrent.futures import ThreadPoolExecutor
import os
import select
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cgimg import http_dispatch as dispatch


_CHILD = """
import os, signal, sys, time
fd, mode = int(sys.argv[1]), sys.argv[2]
if mode == "ignore_term":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
os.write(fd, b"R")
os.close(fd)
sys.stdin.read()
if mode == "ignore_term":
    time.sleep(10)
if mode == "error":
    sys.exit(1)
print("bad json")
"""
_KEY = ("synthetic", "cleanup")


@pytest.fixture
def worker(monkeypatch):
    popen = subprocess.Popen
    work = SimpleNamespace(account_id=_KEY[0], lease_id=_KEY[1], purpose="generate")
    payload = SimpleNamespace(model_dump_json=Mock(return_value="{}"), _deadline=time.monotonic() + 10)
    state = SimpleNamespace(work=work, payload=payload, child=None, mode="normal", inputs=[],
                            check=Mock(return_value=True), finish=Mock(return_value="released"),
                            release=Mock(), fault=None, communicating=threading.Event())

    def spawn(_command, **kwargs):
        assert state.child is None
        read, write = os.pipe()
        try:
            kwargs["pass_fds"] = (*kwargs.get("pass_fds", ()), write)
            command = [sys.executable, "-I", "-S", "-c", _CHILD, str(write), state.mode]
            state.child = child = popen(command, **kwargs)
            assert select.select([read], [], [], 3)[0] and os.read(read, 1) == b"R"
        finally:
            os.close(write)
            os.close(read)
        communicate = child.communicate

        def tracked(input=None, timeout=None):
            if input is not None:
                state.inputs.append(input)
            state.communicating.set()
            if state.fault is not None:
                fault, state.fault = state.fault, None
                raise fault
            return communicate(input, timeout=timeout)

        child.communicate = tracked
        return child

    monkeypatch.setattr(subprocess, "Popen", spawn)
    monkeypatch.setattr(dispatch.http_managed, "can_finish", state.check)
    monkeypatch.setattr(dispatch.http_managed_usage, "finish", state.finish)
    monkeypatch.setattr(dispatch.http_managed, "release", state.release)
    try:
        yield state
    finally:
        if state.child is not None:
            if state.child.poll() is None:
                state.child.kill()
            state.child.wait(timeout=3)
            state.child.stdin.close()
            state.child.stdout.close()


def assert_reaped(worker, failure=None):
    child = worker.child
    assert child.returncode is not None
    assert child.stdin.closed and child.stdout.closed
    assert _KEY not in dispatch._processes
    if worker.work.purpose == "generate":
        worker.finish.assert_called_once_with(worker.work, failure, exit_code=child.returncode)
        worker.release.assert_not_called()
    else:
        worker.finish.assert_not_called()


@pytest.mark.parametrize("expired", [False, True])
def test_before_spawn_failure_has_no_child_or_registration(worker, expired):
    if expired:
        worker.payload._deadline = time.monotonic() - 1
    else:
        worker.payload.model_dump_json.side_effect = ValueError("serialization failed")
    with pytest.raises(dispatch.RequestDeadlineExceeded if expired else ValueError):
        dispatch.run_managed(worker.work, worker.payload)
    assert worker.child is None and _KEY not in dispatch._processes
    worker.finish.assert_called_once_with(worker.work, "worker_start_failed", exit_code=None)


@pytest.mark.parametrize("stage", ["check", "communicate"])
@pytest.mark.parametrize("purpose", ["generate", "maintenance"])
def test_parent_failure_reaps_blocked_child_and_preserves_error(worker, stage, purpose):
    worker.work.purpose = purpose
    fault = OSError("injected failure")
    if stage == "check":
        worker.check.side_effect = fault
    else:
        worker.fault = fault
    with pytest.raises(OSError) as exc:
        dispatch.run_managed(worker.work, worker.payload if purpose == "generate" else None)
    assert exc.value is fault
    assert_reaped(worker, "worker_failed")
    worker.release.assert_not_called()
    assert worker.inputs == ([] if stage == "check" else ["{}" if purpose == "generate" else ""])


def test_deadline_expires_after_spawn_before_first_write(worker, monkeypatch):
    def expire(_work):
        assert _KEY in dispatch._processes
        monkeypatch.setattr(dispatch, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + 20))
        return True

    worker.check.side_effect = expire
    with pytest.raises(RuntimeError):
        dispatch.run_managed(worker.work, worker.payload)
    assert_reaped(worker, "worker_timeout")
    assert not worker.inputs


def test_cancel_before_write_does_not_settle_on_behalf_of_owner(worker):
    checking, resume = threading.Event(), threading.Event()

    def pause(_work):
        checking.set()
        assert resume.wait(4)
        return True

    worker.check.side_effect = pause
    with ThreadPoolExecutor(1) as pool:
        result = pool.submit(dispatch.run_managed, worker.work, worker.payload)
        try:
            assert checking.wait(3)
            dispatch.cancel_managed(*_KEY)
            assert _KEY in dispatch._processes
            worker.finish.assert_not_called()
        finally:
            resume.set()
        with pytest.raises(RuntimeError):
            result.result(timeout=3)
    assert_reaped(worker, "worker_interrupted")
    assert not worker.inputs


def test_bad_response_preserves_completed_exit_status(worker):
    with pytest.raises(ValueError):
        dispatch.run_managed(worker.work, worker.payload)
    assert_reaped(worker, "worker_protocol_error")
    assert worker.inputs == ["{}"] and worker.child.returncode == 0


@pytest.mark.parametrize("purpose", ["generate", "maintenance"])
def test_communication_timeout_does_not_resend_input_or_release_maintenance(worker, purpose):
    worker.work.purpose = purpose
    worker.fault = subprocess.TimeoutExpired("synthetic", 1)
    with pytest.raises(RuntimeError):
        dispatch.run_managed(worker.work, worker.payload if purpose == "generate" else None, timeout=1)
    assert_reaped(worker, "worker_timeout")
    assert worker.child.returncode == -signal.SIGKILL and len(worker.inputs) <= 1
    worker.release.assert_not_called()


@pytest.mark.parametrize("mode", ["normal", "error", "ignore_term"])
def test_maintenance_release_and_cancellation_during_communication(worker, mode):
    worker.work.purpose = "maintenance"
    worker.mode = mode
    with ThreadPoolExecutor(1) as pool:
        result = pool.submit(dispatch.run_managed, worker.work, timeout=6)
        if mode == "ignore_term":
            assert worker.communicating.wait(3)
            dispatch.cancel_managed(*_KEY)
        if mode == "normal":
            assert result.result(timeout=3) is None
        else:
            with pytest.raises(RuntimeError):
                result.result(timeout=3)
    assert_reaped(worker)
    if mode == "ignore_term":
        assert worker.child.returncode == -signal.SIGKILL
        worker.release.assert_not_called()
    else:
        worker.release.assert_called_once_with(worker.work)
