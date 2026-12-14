"""Exercise the optional SQLite transport with a local request substitute."""
import time
from types import SimpleNamespace

import pytest

from cgimg import http_managed
from cgimg.http_accounts import ID_FIELD
from cgimg.http_managed_outcome import UpstreamIssue
from cgimg.http_release import ADMITTED_ENV, INSTANCE_FD_ENV, worker_options
from cgimg.http_sqlite_generation import claim_generation, generation_status, pending_generations
from cgimg.http_sqlite_ledger import LedgerUnavailable
from cgimg.http_sqlite_worker import SqliteTransportWork, open_sqlite_worker
from cgimg.http_upstream_transport import install_hooks
from tests.test_http_sqlite_permit import _replace, stores
from tests.test_http_sqlite_usage import scenario


@pytest.fixture
def transport(stores, scenario, monkeypatch):
    permit, _, ledger, gate, target = stores
    _, account, _ = scenario
    _replace(permit, target, "running")
    ledger.insert_account(account)
    attempt = claim_generation(ledger, account[ID_FIELD], time.time() + 10)
    assert attempt is not None
    with gate.instance(), gate.enter() as accepted:
        assert accepted
        env = worker_options({})["env"]
        for name in (ADMITTED_ENV, INSTANCE_FD_ENV):
            monkeypatch.setenv(name, env[name])

        def unexpected_json(*_args, **_kwargs):
            pytest.fail("SQLite transport accessed the JSON account state")

        for name in ("snapshot", "mark_submit", "record_issue", "may_have_submitted"):
            monkeypatch.setattr(http_managed, name, unexpected_json)
        startup = open_sqlite_worker(ledger.path.parent, ledger.identity, permit, attempt,
                                     deadline=time.monotonic() + 5)
        yield startup, SqliteTransportWork(startup)


def _install(startup, work, request):
    token = startup.account["access_token"]
    session = SimpleNamespace(request=request, headers={"authorization": f"Bearer {token}"})
    backend = SimpleNamespace(session=session, access_token=token,
                              _stream_picture_conversation=lambda *_: iter(()))
    return install_hooks(backend, work, sqlite_worker=True)


def test_only_original_trusted_submit_invokes_transport(transport):
    startup, work = transport
    calls = []

    def request(method, url, **kwargs):
        calls.append(url)
        if url.endswith("/f/conversation"):
            assert generation_status(startup.ledger, startup.attempt).submit_intent_at is not None
            assert kwargs["headers"]["Authorization"] == f"Bearer {startup.account['access_token']}"
        return SimpleNamespace(status_code=200, headers={})

    backend = _install(startup, work, request)
    prepare = "https://chatgpt.com/backend-api/f/conversation/prepare"
    submit = "https://chatgpt.com/backend-api/f/conversation"
    backend.session.request("POST", prepare)
    assert generation_status(startup.ledger, startup.attempt).submit_intent_at is None
    with pytest.raises(RuntimeError, match="Untrusted"):
        backend.session.request("POST", submit, headers={"authorization": "Bearer wrong"})
    with pytest.raises(RuntimeError, match="Untrusted"):
        backend.session.request("GET", submit)
    backend.session.request("POST", submit)
    with pytest.raises(LedgerUnavailable, match="submission intent"):
        backend.session.request("POST", submit)
    assert calls == [prepare, submit]


@pytest.mark.parametrize("explicit", [True, False])
def test_only_complete_explicit_rejection_updates_ledger(transport, explicit):
    startup, work = transport
    close = []
    response = SimpleNamespace(status_code=429, headers={"Retry-After": "90"}, close=lambda: close.append(True),
                               text='{"error":{"code":"quota_exhausted"}}' if explicit
                               else '{"error":{"code":"quota_exhausted"},"task_id":"ambiguous"}')
    backend = _install(startup, work, lambda *_args, **_kwargs: response)
    with pytest.raises(UpstreamIssue):
        backend.session.request("POST", "https://chatgpt.com/backend-api/f/conversation", stream=True)
    status = generation_status(startup.ledger, startup.attempt)
    assert status.submit_intent_at is not None
    assert (status.confirmed_rejection_at is not None) is explicit
    assert pending_generations(startup.ledger) == [startup.attempt]
    assert close == [True]
    with pytest.raises(RuntimeError, match="request stopped"):
        backend.session.request("GET", "https://chatgpt.com/backend-api/me")


def test_submit_fences_replacement_token(transport):
    startup, work = transport

    def unexpected_transport(*_args, **_kwargs):
        pytest.fail("Unexpected request with mismatched credentials")

    backend = _install(startup, work, unexpected_transport)
    backend.access_token = "other"
    backend.session.headers = {"authorization": "Bearer other"}
    with pytest.raises(LedgerUnavailable, match="credentials do not match"):
        backend.session.request("POST", "https://chatgpt.com/backend-api/f/conversation")
    assert generation_status(startup.ledger, startup.attempt).submit_intent_at is None


def test_failed_intent_write_prevents_transport(transport):
    startup, work = transport
    with startup.ledger._transaction(write=True) as db:
        db.execute("""
            CREATE TRIGGER fail_intent BEFORE UPDATE OF submit_intent_at ON generation_attempts
            BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END
        """)

    def unexpected_transport(*_args, **_kwargs):
        pytest.fail("Transport ran without a durable submission intent")

    backend = _install(startup, work, unexpected_transport)
    with pytest.raises(LedgerUnavailable):
        backend.session.request("POST", "https://chatgpt.com/backend-api/f/conversation")
    assert generation_status(startup.ledger, startup.attempt).submit_intent_at is None
    assert pending_generations(startup.ledger) == [startup.attempt]
