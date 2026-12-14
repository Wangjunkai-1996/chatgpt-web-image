"""Deferred process exits must not release slots or publish late images."""
from collections import Counter
from threading import Event
from types import SimpleNamespace
import subprocess
from unittest.mock import Mock

import pytest

from cgimg import http_dispatch as dispatch, http_maintenance, http_worker_cleanup as cleanup
from cgimg import http_account_lock_timing as timing
from tests.test_http_dispatch import accounts, image, make_dispatcher, payload


def assert_unregistered(*children):
    with cleanup.process_lock:
        assert cleanup.process_lock.wait_for(
            lambda: all(item.process not in children for item in cleanup.processes.values()), timeout=3)


class LateChild:
    returncode = None

    def __init__(self):
        self.exited = Event()

    def communicate(self, stdin, timeout):
        raise subprocess.TimeoutExpired("synthetic", timeout)

    def kill(self):
        pass

    def wait(self, timeout):
        if not self.exited.wait(timeout):
            raise subprocess.TimeoutExpired("synthetic", timeout)
        self.returncode = -9
        return -9


def test_pending_slots_survive_request_and_blocked_sibling_finish(monkeypatch, make_dispatcher):
    children = {str(i): LateChild() for i in range(2)}
    entered, resume, second = Event(), Event(), Event()
    settlements = []

    def finish(work, code, *, exit_code):
        assert work.diagnostic_fd is None
        settlements.append((work.account_id, code, exit_code))
        if work.account_id == "0":
            entered.set()
            assert resume.wait(3)
        else:
            second.set()
        return "released"

    def run(identifier, request):
        if identifier == "2":
            return image(identifier)
        work = SimpleNamespace(account_id=identifier, lease_id="pending", purpose="generate")
        return dispatch.run_managed(work, request)

    monkeypatch.setattr(cleanup, "_CLEANUP_TIMEOUT", 0.01)
    monkeypatch.setattr(subprocess, "Popen", lambda command, **_: children[command[3]])
    monkeypatch.setattr(dispatch.http_managed, "can_finish", lambda _: True)
    monkeypatch.setattr(dispatch.http_managed_usage, "finish", finish)
    dispatcher = make_dispatcher(accounts(3), run)
    try:
        assert dispatcher.generate(payload(3)) == image("2")
        assert dispatcher.activity() == dict(active_images=2, active_image_requests=0, waiting_image_requests=0)
        assert not settlements
        children["0"].exited.set()
        assert entered.wait(2)
        children["1"].exited.set()
        assert second.wait(2)
        with dispatcher._lock:
            assert dispatcher._lock.wait_for(lambda: dispatcher.active_count == 1, timeout=2)
        assert ("0", "pending") in dispatch._processes
    finally:
        resume.set()
        for child in children.values():
            child.exited.set()
        assert_unregistered(*children.values())
    assert dispatcher.active_count == 0
    assert settlements == [("0", "worker_timeout", -9), ("1", "worker_timeout", -9)]


def test_early_completion_callback_and_settlement_failure_keep_sibling(make_dispatcher):
    def run(identifier, request):
        if identifier == "0":
            pending = cleanup.PendingExit(("0", "unused"), cleanup.Child(LateChild()), None)
            pending.done.set_result(None)
            raise pending
        if identifier == "1":
            raise RuntimeError("settlement failed")
        return image(identifier)

    dispatcher = make_dispatcher(accounts(3), run)
    assert dispatcher.generate(payload(3)) == image("2")
    assert dispatcher.active_count == 0


def test_maintenance_stopped_before_registration(monkeypatch):
    work = SimpleNamespace(account_id="synthetic", lease_id="pending", purpose="validate", stop_event=Event())
    work.stop_event.set()
    spawn, release = Mock(), Mock()
    monkeypatch.setattr(subprocess, "Popen", spawn)
    monkeypatch.setattr(dispatch.http_managed, "release", release)
    with pytest.raises(RuntimeError, match="Maintenance stopped"):
        dispatch.run_managed(work)
    spawn.assert_not_called()
    release.assert_called_once_with(work)


@pytest.mark.parametrize("fail", [False, True])
def test_diagnostic_teardown_keeps_settled_result_or_original_error(monkeypatch, fail):
    work = SimpleNamespace(account_id="0", lease_id="settled", purpose="generate")
    child = Mock(returncode=0)
    child.communicate.return_value = ('{"data":[{"b64_json":"ok"}]}', "")
    finish = Mock(return_value="released")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: child)
    monkeypatch.setattr(dispatch.http_managed, "can_finish", lambda _: True)
    monkeypatch.setattr(dispatch.http_managed_usage, "finish", finish)
    monkeypatch.setattr(dispatch.diag, "_log_timing", Mock(side_effect=OSError()))
    if fail:
        child.communicate.side_effect = ValueError("first fault")
        with pytest.raises(ValueError, match="first fault"):
            dispatch.run_managed(work, payload())
    else:
        assert dispatch.run_managed(work, payload()) == image("ok")
    assert work.diagnostic_fd is None
    finish.assert_called_once_with(work, "worker_failed" if fail else None, exit_code=0)


@pytest.mark.parametrize("fault", ["diagnostics", "pipe"])
def test_secondary_failure_does_not_orphan_pending_child(monkeypatch, make_dispatcher, fault):
    monkeypatch.setattr(timing, "_histogram", Counter())
    child = LateChild()
    child.stdin, child.stdout = Mock(), Mock()
    if fault == "diagnostics":
        monkeypatch.setattr(dispatch.diag, "_log_timing", Mock(side_effect=OSError()))
    else:
        child.stdin.close.side_effect = ValueError()
    work = SimpleNamespace(account_id="0", lease_id="pending", purpose="generate")
    finish = Mock(return_value="released")
    monkeypatch.setattr(cleanup, "_CLEANUP_TIMEOUT", 0.01)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: child)
    monkeypatch.setattr(dispatch.http_managed, "can_finish", lambda _: True)
    monkeypatch.setattr(dispatch.http_managed_usage, "finish", finish)
    dispatcher = make_dispatcher(accounts(1), lambda _, request: dispatch.run_managed(work, request))
    try:
        with pytest.raises(RuntimeError, match="No image worker succeeded"):
            dispatcher.generate(payload())
        assert dispatcher.active_count == 1
        assert work.diagnostic_fd is None
        child.stdout.close.assert_called_once()
        finish.assert_not_called()
    finally:
        child.exited.set()
        assert_unregistered(child)
    assert not dispatcher.active_count
    finish.assert_called_once_with(work, "worker_timeout", exit_code=-9)
    timings = {(row["phase"], row["outcome"]): row["count"]
               for row in timing.pool_timing_snapshot()["series"] if row["operation"] == "managed_worker"}
    assert timings == {
        ("spawn", "ok"): 1,
        ("exit_wait", "error"): 1,
        ("cleanup_wait", "error"): 1,
        ("deferred_exit_wait", "ok"): 1,
        ("settlement", "ok"): 1,
    }


def test_maintenance_close_keeps_pending_child_visible_until_exit(monkeypatch, caplog):
    work = SimpleNamespace(account_id="0", lease_id="maint", purpose="validate")
    child, handed_off = LateChild(), Event()
    start = cleanup.PendingExit.start

    def observe(pending):
        start(pending)
        handed_off.set()

    claim, release = Mock(return_value=work), Mock()
    monkeypatch.setattr(cleanup, "_CLEANUP_TIMEOUT", 0.01)
    monkeypatch.setattr(cleanup.PendingExit, "start", observe)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: child)
    monkeypatch.setattr(dispatch.http_managed, "can_finish", lambda _: True)
    monkeypatch.setattr(dispatch.http_managed, "claim_maintenance", claim)
    monkeypatch.setattr(dispatch.http_managed, "release", release)
    maintenance = http_maintenance.Maintenance()
    maintenance.start()
    try:
        assert handed_off.wait(2)
        maintenance.close()
        assert not maintenance.thread.is_alive()
        assert cleanup.drain_pending() is False
        assert "image_worker_shutdown_incomplete" in caplog.text
        assert ("0", "maint") in cleanup.processes
    finally:
        maintenance.stop_event.set()
        child.exited.set()
        maintenance.thread.join(timeout=2)
        assert_unregistered(child)
    assert cleanup.drain_pending() is True
    claim.assert_called_once()
    release.assert_not_called()
