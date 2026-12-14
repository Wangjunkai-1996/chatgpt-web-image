"""Exercise SQLite worker startup using an inherited release descriptor."""
from dataclasses import replace
import subprocess
import sys
import time

import pytest

from cgimg.http_accounts import ID_FIELD
from cgimg.http_capacity import RequestDeadlineExceeded
from cgimg.http_release import ADMITTED_ENV, INSTANCE_FD_ENV, WriteDenied, worker_options
from cgimg.http_sqlite_generation import block_generation_submission, claim_generation
from cgimg.http_sqlite_ledger import LedgerUnavailable
from cgimg.http_sqlite_worker import open_sqlite_worker
from tests.test_http_sqlite_permit import _replace, stores


@pytest.fixture
def admitted_account(stores):
    permit, _, guarded, gate, target = stores
    _replace(permit, target, "running")
    guarded.insert_account({ID_FIELD: "selected", "access_token": "synthetic-worker-secret"})
    guarded.insert_account({ID_FIELD: "other", "access_token": "synthetic-other-secret"})
    attempt = claim_generation(guarded, "selected", time.time() + 20)
    assert attempt is not None
    return permit, guarded, gate, target, attempt


def test_child_opens_exact_admitted_attempt_during_drain(admitted_account):
    permit, guarded, gate, target, attempt = admitted_account
    script = """
import sys
import time
from cgimg.http_sqlite_generation import GenerationAttempt
from cgimg.http_sqlite_ledger import LedgerIdentity
from cgimg.http_sqlite_worker import open_sqlite_worker

directory, ledger, batch, permit, *attempt = sys.argv[1:]
startup = open_sqlite_worker(directory, LedgerIdentity(ledger, batch), permit,
    GenerationAttempt(*attempt), deadline=time.monotonic() + 5)
assert startup.account['_cgimg_http_id'] == 'selected'
assert startup.account['access_token'] == 'synthetic-worker-secret'
assert 'synthetic-worker-secret' not in repr(startup)
"""
    with gate.instance(), gate.enter() as accepted:
        assert accepted
        _replace(permit, target, "draining")
        result = subprocess.run([sys.executable, "-c", script, str(guarded.path.parent),
                                 guarded.identity.ledger_id, guarded.identity.batch_id, str(permit),
                                 *attempt._key()], capture_output=True, timeout=8, **worker_options({}))
    assert result.returncode == 0, result.stderr.decode()
    assert result.stdout == result.stderr == b""


def test_scope_and_descriptor_both_required_even_when_running(admitted_account, monkeypatch):
    permit, guarded, gate, _, attempt = admitted_account
    for name in (ADMITTED_ENV, INSTANCE_FD_ENV):
        monkeypatch.delenv(name, raising=False)

    def start():
        return open_sqlite_worker(guarded.path.parent, guarded.identity, permit, attempt,
                                  deadline=time.monotonic() + 5)

    with pytest.raises(WriteDenied, match="not admitted"):
        start()
    with gate.instance(), gate.enter() as accepted:
        assert accepted
        env = worker_options({})["env"]
        monkeypatch.setenv(ADMITTED_ENV, env[ADMITTED_ENV])
        with pytest.raises(WriteDenied, match="not admitted"):
            start()
        monkeypatch.setenv(INSTANCE_FD_ENV, env[INSTANCE_FD_ENV])
        monkeypatch.setenv(ADMITTED_ENV, "null")
        with pytest.raises(WriteDenied, match="not admitted"):
            start()


@pytest.mark.parametrize("fault", ["wrong_lease", "rotated", "missing_alias", "blocked", "expired", "frozen"])
def test_invalid_attempt_keeps_account_private(admitted_account, monkeypatch, fault):
    permit, guarded, gate, target, attempt = admitted_account
    start_clock = time.time
    if fault == "wrong_lease":
        attempt = replace(attempt, lease_id="wrong")
    elif fault == "rotated":
        with guarded._transaction(write=True) as db:
            db.execute("UPDATE accounts SET payload=json_set(payload, '$.access_token', 'rotated') WHERE id='selected'")
    elif fault == "missing_alias":
        with guarded._transaction(write=True) as db:
            db.execute("DELETE FROM held_aliases WHERE alias='id:selected'")
    elif fault == "blocked":
        assert block_generation_submission(guarded, attempt)
    elif fault == "expired":
        start_clock = lambda: time.time() + 25

    with gate.instance(), gate.enter() as accepted:
        assert accepted
        env = worker_options({})["env"]
        for name in (ADMITTED_ENV, INSTANCE_FD_ENV):
            monkeypatch.setenv(name, env[name])
        if fault == "frozen":
            _replace(permit, target, "frozen")
        with pytest.raises(WriteDenied if fault == "frozen" else LedgerUnavailable):
            open_sqlite_worker(guarded.path.parent, guarded.identity, permit, attempt,
                               deadline=time.monotonic() + 5, clock=start_clock)


def test_deadline_expires_before_account_is_exposed(admitted_account, monkeypatch):
    permit, guarded, gate, _, attempt = admitted_account
    with gate.instance(), gate.enter() as accepted:
        assert accepted
        env = worker_options({})["env"]
        for name in (ADMITTED_ENV, INSTANCE_FD_ENV):
            monkeypatch.setenv(name, env[name])
        ticks = iter([0, 0, 5])
        with pytest.raises(RequestDeadlineExceeded):
            open_sqlite_worker(guarded.path.parent, guarded.identity, permit, attempt,
                               deadline=5, monotonic=lambda: next(ticks))
