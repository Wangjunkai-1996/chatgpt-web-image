from pathlib import Path
import subprocess
import sys
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cgimg import http_accounts, http_worker_cleanup
from cgimg.http_release import ADMITTED_ENV, STATE_ENV, ReleaseGate, maintenance_claim, worker_options


@pytest.fixture
def gate(tmp_path, monkeypatch):
    ledger = tmp_path / "accounts" / "auth.json"
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(ledger.parent))
    http_accounts._save_all([{"access_token": "test-only"}])
    monkeypatch.setenv(STATE_ENV, str(tmp_path / "release.json"))
    release = ReleaseGate(tmp_path / "release.json", ledger)
    release.transition("running", initialize=True)
    return release


def test_worker_can_settle_during_drain_and_holds_instance_lock(gate, monkeypatch):
    write = (
        "from cgimg import http_accounts, http_worker; "
        "input(); http_worker._check_release_permission(); "
        "http_accounts._save_all([{'access_token': 'finished'}]); input()"
    )
    monkeypatch.setenv(ADMITTED_ENV, "1")
    with gate.instance():
        with gate.enter() as accepted:
            assert accepted
            gate.transition("draining")
            child = subprocess.Popen([sys.executable, "-c", write], stdin=subprocess.PIPE,
                                     text=True, **worker_options({}))
        outsider = subprocess.run([sys.executable, "-c",
                                   "from cgimg import http_accounts; http_accounts._save_all([])"],
                                  **worker_options({}), capture_output=True, text=True, timeout=5)
        assert outsider.returncode != 0
        assert "HTTP account store unavailable" in outsider.stderr
    try:
        with pytest.raises(BlockingIOError), gate.instance():
            pass
        child.communicate("finish\nquit\n", timeout=5)
        assert child.returncode == 0
        assert http_accounts._read_all(migrate=False)[0]["access_token"] == "finished"
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
    with gate.instance():
        pass


def test_unadmitted_worker_cannot_start_while_running(gate):
    child = subprocess.run([sys.executable, "-c",
                           "from cgimg.http_worker import _check_release_permission; _check_release_permission()"],
                           capture_output=True, text=True, timeout=5)
    assert child.returncode != 0
    assert "HTTP worker was not admitted" in child.stderr


def test_freeze_waits_for_active_commit(gate, monkeypatch):
    blocked, unblocked, finished = Event(), Event(), Event()
    replace = http_accounts._replace_accounts

    def slow_replace(path, rows):
        blocked.set()
        assert unblocked.wait(5)
        replace(path, rows)

    started = Event()

    def writer():
        with gate.enter() as accepted:
            assert accepted
            started.set()
            assert run.wait(5)
            http_accounts._save_all([{"access_token": "committed"}])

    def freeze():
        gate.transition("frozen", revision=revision)
        finished.set()

    run = Event()
    monkeypatch.setattr(http_accounts, "_replace_accounts", slow_replace)
    saving, freezing = Thread(target=writer), Thread(target=freeze)
    saving.start()
    try:
        assert started.wait(5)
        revision = gate.transition("draining")
        run.set()
        assert blocked.wait(5)
        freezing.start()
        assert not finished.wait(0.05)
    finally:
        run.set()
        unblocked.set()
        saving.join(5)
        if freezing.ident is not None:
            freezing.join(5)
    assert finished.is_set()
    before = gate.ledger.read_bytes()
    with pytest.raises(http_accounts.StoreUnavailable):
        http_accounts._save_all([])
    assert gate.ledger.read_bytes() == before
    assert b"committed" in before


def test_maintenance_racing_with_drain_cannot_claim_but_can_settle(gate):
    with gate.enter("maintenance") as accepted:
        assert accepted
        gate.transition("draining")
        with maintenance_claim(), pytest.raises(http_accounts.StoreUnavailable):
            http_accounts._save_all([])
        http_accounts._save_all([{"access_token": "settled"}])
    with gate.enter("maintenance") as accepted:
        assert not accepted
    assert gate.snapshot()["maintenance"] == 0


def test_deferred_settlement_keeps_original_permission(gate):
    with gate.enter() as accepted:
        assert accepted
        gate.transition("draining")
        process = SimpleNamespace(returncode=0)
        child = http_worker_cleanup.Child(process)
        finish = Mock(side_effect=lambda _: http_accounts._save_all([{"access_token": "reaped"}]))
        key = ("test", "lease")
        with http_worker_cleanup.process_lock:
            http_worker_cleanup.processes[key] = child
        pending = http_worker_cleanup.PendingExit(key, child, finish)
        pending.start()
    pending.done.result(timeout=5)
    assert http_worker_cleanup.drain_pending()
    finish.assert_called_once_with(0)
    assert b"reaped" in Path(gate.ledger).read_bytes()
