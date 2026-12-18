"""Exercise the quota recheck runner with synthetic subprocesses."""
from concurrent.futures import ThreadPoolExecutor
import subprocess
import sys
from threading import Event
import time

import pytest

from cgimg import http_sqlite_maintenance_process as runner
from cgimg.http_accounts import ID_FIELD
from cgimg.http_managed_schema import M, _epoch, timestamp
from cgimg.http_release import worker_options
from cgimg.http_sqlite_ledger import LedgerUnavailable
from cgimg.http_sqlite_maintenance import claim_quota_recheck
from cgimg.http_sqlite_maintenance_proof import _read_proof
from tests.test_http_sqlite_permit import _replace, stores
from tests.test_http_sqlite_usage import scenario


_SUCCESS_SCRIPT = """
import sys
import time
from cgimg.http_account_proof import Proof
from cgimg.http_sqlite_maintenance_process import worker_main

def inspect(access_token, identity, deadline):
    assert access_token == 'synthetic-access'
    assert access_token not in sys.argv
    assert identity == {'email': 'synthetic@example.test', 'user_id': 'synthetic-id', 'workspace_id': 'personal'}
    assert deadline > time.monotonic()
    return Proof(identity['user_id'], identity['email'], identity['workspace_id'], 1, None)

worker_main(inspect)
"""


_FAKE_UPSTREAM = """
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

from curl_cffi.requests import Session
import cgimg._vendor_path
from services.account_service import account_service
from services.openai_backend_api import OpenAIBackendAPI

calls = Path(sys.argv.pop(1))
mode = sys.argv.pop(1)
token = 'fixture-candidate-access' if mode.startswith('pending_') else 'synthetic-access'
mode = mode.removeprefix('pending_')
account_id = 'wrong-user' if mode == 'identity_mismatch' else 'synthetic-id'
workspace_id = 'wrong-workspace' if mode == 'workspace_mismatch' else 'personal'
plan_type = 'plus' if mode == 'paid_plan' else 'free'
assert token not in sys.argv
answers = {
    ('GET', 'https://chatgpt.com/backend-api/me'): ('me', {'id': account_id, 'email': 'synthetic@example.test'}),
    ('GET', 'https://chatgpt.com/backend-api/accounts/check/v4-2023-04-27?timezone_offset_min=-480'):
        ('plan', {'accounts': {'default': {'account': {'account_id': workspace_id, 'plan_type': plan_type,
                                                       'account_structure': 'personal'}}}}),
    ('POST', 'https://chatgpt.com/backend-api/conversation/init'):
        ('quota', {'limits_progress': [{'feature_name': 'image_gen', 'remaining': 1, 'total': 5}]}),
}

def forbidden(*args, **kwargs):
    raise AssertionError('maintenance tried the account pool')

def request(self, method, url, **kwargs):
    headers = {key.lower(): value for key, value in kwargs['headers'].items()}
    assert headers['authorization'] == 'Bearer ' + token
    assert kwargs['allow_redirects'] is False and kwargs['verify'] is True
    assert 0 < kwargs['timeout'] < 5
    name, payload = answers.pop((method, url))
    with calls.open('a') as output:
        print(name, file=output)
    if mode == 'redirect':
        return SimpleNamespace(status_code=302, headers={'Location': 'https://untrusted.invalid/'})
    if mode == 'auth_invalid':
        return SimpleNamespace(status_code=401)
    if mode.startswith('http_'):
        _, target, status = mode.split('_')
        if name == target:
            return SimpleNamespace(status_code=int(status), headers={'Retry-After': '900'}, text='private-upstream-body')
    return SimpleNamespace(status_code=200, json=lambda: payload)

account_service.get_account = forbidden
account_service.get_available_access_token = forbidden
Session.request = request
if mode == 'untrusted_endpoint':
    OpenAIBackendAPI._get_me = lambda self: self.session.get(
        'https://untrusted.invalid/', headers=self._headers('/backend-api/me'))
runpy.run_module('cgimg.http_sqlite_maintenance_process', run_name='__main__', alter_sys=True)
"""


@pytest.fixture
def runtime(stores, scenario):
    permit, _, ledger, gate, target = stores
    _, row, now = scenario
    row[M]["next_check_at"] = timestamp(now - 1)
    _replace(permit, target, "running")
    ledger.insert_account(row)
    return gate, ledger, row


def _python(script):
    return [sys.executable, "-c", script]


def test_admitted_worker_publishes_exact_bound_proof(runtime):
    gate, ledger, row = runtime
    with gate.instance():
        assert runner.run_quota_recheck(ledger, _python(_SUCCESS_SCRIPT), timeout=5)
        assert gate.snapshot()["maintenance"] == 0
    updated = ledger.get_account(row[ID_FIELD])[M]
    assert (updated["quota_remaining"], updated["usage_revision"], updated["successful_images_total"]) == (1, 91, 70)
    assert updated["state"] == "ready"
    with ledger._transaction() as db:
        assert not db.execute("SELECT * FROM reservations").fetchall()


@pytest.mark.parametrize(("mode", "requests", "state", "observation"), [
    ("success", ["me", "plan", "quota"], "ready", None),
    ("identity_mismatch", ["me"], "review_required", "identity_mismatch"),
    ("workspace_mismatch", ["me", "plan"], "review_required", "identity_mismatch"),
    ("redirect", ["me"], "quota_wait", "upstream_timeout"),
    ("untrusted_endpoint", [], "quota_wait", "upstream_timeout"),
])
def test_real_proof_reader_through_offline_subprocess(runtime, tmp_path, caplog, mode, requests, state, observation):
    gate, ledger, row = runtime
    calls = tmp_path / "upstream-calls"
    command = [*_python(_FAKE_UPSTREAM), str(calls), mode]
    with gate.instance():
        assert runner.run_quota_recheck(ledger, command, timeout=5) is (mode == "success")
    assert (calls.read_text().splitlines() if calls.exists() else []) == requests
    updated = ledger.get_account(row[ID_FIELD])[M]
    assert updated["state"] == state
    assert (updated["quota_remaining"], updated["usage_revision"]) == (
        (1, 91) if mode == "success" else (3, 91 if state == "review_required" else 90))
    assert (updated["observation"] and updated["observation"]["code"]) == observation
    assert "synthetic-access" not in caplog.text
    assert "wrong-user" not in caplog.text


@pytest.mark.parametrize(("target", "status", "code", "stage", "endpoint", "requests"), [
    ("me", 403, "upstream_403", "identity", "web_me", ["me"]),
    ("plan", 503, "upstream_5xx", "plan", "web_accounts", ["me", "plan"]),
    ("quota", 429, "upstream_429", "quota", "web_conversation_init", ["me", "plan", "quota"]),
])
def test_upstream_http_failure_keeps_safe_account_evidence(
    runtime, tmp_path, caplog, target, status, code, stage, endpoint, requests,
):
    gate, ledger, row = runtime
    calls = tmp_path / "upstream-calls"
    command = [*_python(_FAKE_UPSTREAM), str(calls), f"http_{target}_{status}"]
    with gate.instance():
        assert not runner.run_quota_recheck(ledger, command, timeout=5)
        assert claim_quota_recheck(ledger) is None
    assert calls.read_text().splitlines() == requests
    updated = ledger.get_account(row[ID_FIELD])[M]
    observation = updated["observation"]
    assert (observation["code"], observation["source_endpoint"], observation["stage"],
            observation["http_status"]) == (code, endpoint, stage, status)
    assert updated["state"] == "quota_wait"
    assert updated["next_check_at"] > timestamp()
    if status in {429, 503}:
        assert 900 <= _epoch(updated["next_check_at"]) - _epoch(updated["checked_at"]) <= 901
        assert claim_quota_recheck(ledger, clock=lambda: _epoch(updated["next_check_at"]) - 1) is None
    assert (updated["quota_remaining"], updated["usage_revision"]) == (3, 90)
    assert f"reason={code} endpoint={endpoint} http_status={status}" in caplog.text
    assert "private-upstream-body" not in caplog.text
    assert "synthetic-access" not in caplog.text


@pytest.mark.parametrize("response", [
    b'{"code":"upstream_429","endpoint":"web_me","status":503}',
    b'{"code":"upstream_429","endpoint":"web_me","status":429.0}',
    b'{"code":"upstream_429","endpoint":"https://untrusted.invalid/","status":429}',
    b'{"code":"upstream_429","endpoint":"web_me","status":429,"body":"private"}',
    b'{"code":"upstream_429","endpoint":"web_me","status":429,"retry_after":true}',
    b'{"code":"upstream_429","endpoint":"web_me","status":429,"retry_after":-60}',
    b'{"code":"upstream_403","endpoint":"web_me","status":403,"retry_after":900}',
])
def test_quota_worker_rejects_invalid_http_evidence(response):
    with pytest.raises((ValueError, TypeError)):
        _read_proof(response)


@pytest.mark.parametrize(("operation", "expected_reason"), [
    ("startup", "worker_start_failed"),
    ("print('not a proof')", "worker_protocol_error"),
    ("raise SystemExit(17)", "worker_failed"),
    ("import time; time.sleep(5)", "worker_timeout"),
])
def test_confirmed_subprocess_failures_back_off(runtime, caplog, operation, expected_reason):
    gate, ledger, row = runtime
    command = [str(ledger.path / "nonexistent")] if operation == "startup" else _python(operation)
    timeout = 0.15 if expected_reason == "worker_timeout" else 5
    with gate.instance():
        assert not runner.run_quota_recheck(ledger, command, timeout=timeout)
        assert claim_quota_recheck(ledger) is None
    updated = ledger.get_account(row[ID_FIELD])[M]
    assert updated["observation"]["code"] == "upstream_timeout"
    assert updated["state"] == "quota_wait"
    assert updated["next_check_at"] > timestamp()
    assert expected_reason in caplog.text
    with ledger._transaction() as db:
        assert not db.execute("SELECT * FROM reservations").fetchall()


def test_unconfirmed_child_exit_preserves_hold(runtime, monkeypatch):
    gate, ledger, row = runtime

    class UnconfirmedChild:
        def communicate(self, timeout):
            raise subprocess.TimeoutExpired("fixture", timeout)

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *_args, **_kwargs: UnconfirmedChild())
    monkeypatch.setattr(runner, "stop_child", lambda *_args, **_kwargs: False)
    with gate.instance(), pytest.raises(LedgerUnavailable, match="exit could not be confirmed"):
        runner.run_quota_recheck(ledger, ["fixture"])
    assert claim_quota_recheck(ledger) is None
    assert ledger.get_account(row[ID_FIELD]) == row
    with ledger._transaction() as db:
        assert db.execute("SELECT account_id FROM reservations").fetchone() == (row[ID_FIELD],)


def test_shutdown_stops_child_before_releasing_unchanged_account(runtime, tmp_path, monkeypatch):
    gate, ledger, row = runtime
    started = tmp_path / "started"
    stop_event = Event()
    command = [*_python("import sys, time; from pathlib import Path; Path(sys.argv[1]).touch(); time.sleep(10)"),
               str(started)]
    processes = []
    launch = subprocess.Popen

    def track_launch(*args, **kwargs):
        process = launch(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(runner.subprocess, "Popen", track_launch)
    with gate.instance(), ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(runner.run_quota_recheck, ledger, command, timeout=6, stop_event=stop_event)
        try:
            deadline = time.monotonic() + 3
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert started.exists()
            assert processes[0].returncode is None and claim_quota_recheck(ledger) is None
        finally:
            stop_event.set()
        assert future.result(timeout=2) is False
        assert runner.run_quota_recheck(ledger, command, stop_event=stop_event) is False
    assert len(processes) == 1 and processes[0].returncode < 0
    assert ledger.get_account(row[ID_FIELD]) == row
    assert claim_quota_recheck(ledger)


def test_worker_requires_the_inherited_permit_descriptor(runtime):
    gate, ledger, row = runtime
    with gate.instance(), gate.enter("maintenance") as accepted:
        assert accepted
        work = claim_quota_recheck(ledger)
        identity = ledger.identity
        command = [*_python(_SUCCESS_SCRIPT), str(ledger.path.parent), identity.ledger_id,
                   identity.batch_id, str(identity.version), str(gate.path),
                   work.account_id, work.lease_id, str(time.monotonic() + 5)]
        options = worker_options({})
        unadmitted = subprocess.run(command, env=options["env"], capture_output=True, timeout=5)
        assert unadmitted.returncode != 0
        assert b"worker was not admitted" in unadmitted.stderr
        assert b"synthetic-access" not in unadmitted.stdout + unadmitted.stderr
