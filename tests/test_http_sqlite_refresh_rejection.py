"""Exercise SQLite OAuth rejection with synthetic credentials and responses."""
from types import SimpleNamespace

import pytest

from cgimg import http_upstream
from cgimg.http_managed_outcome import UpstreamIssue
from cgimg.http_managed_schema import M
from cgimg.http_sqlite_admin import receive
from cgimg.http_sqlite_generation import (
    claim_generation, finish_generation, generation_status, pending_generations, record_submit_intent,
)
from cgimg.http_sqlite_ledger import LedgerUnavailable
from cgimg.http_sqlite_maintenance import claim_quota_recheck
from tests.test_http_managed import DIGEST, command
from tests.test_http_sqlite_transport import scenario, stores, transport


def _oauth(monkeypatch, startup, callback):
    monkeypatch.setattr(http_upstream.tokens, "_jwt_exp", lambda _: 1)

    def send(url, **options):
        assert url == http_upstream.tokens._TOKEN_URL
        assert options["allow_redirects"] is False
        assert options["data"]["refresh_token"] == startup.account["refresh_token"]
        assert generation_status(startup.ledger, startup.attempt).refresh_pending
        return callback()

    monkeypatch.setattr(http_upstream.tokens.requests, "post", send)


@pytest.mark.parametrize(("status_code", "payload", "code"), [
    (400, '{"error":"invalid_grant"}', "invalid_grant"),
    (401, '{"error":{"code":"token_revoked"}}', "token_revoked"),
])
def test_confirmed_oauth_rejection_releases_after_exit(transport, monkeypatch, status_code, payload, code):
    startup, work = transport
    ledger, attempt = startup.ledger, startup.attempt
    _oauth(monkeypatch, startup, lambda: SimpleNamespace(status_code=status_code, text=payload, headers={}))
    with pytest.raises(UpstreamIssue, match=code):
        http_upstream.refresh_if_due(work)
    status = generation_status(ledger, attempt)
    assert not status.refresh_pending and status.submission_blocked and status.submit_intent_at is None
    assert pending_generations(ledger) == [attempt]
    assert not record_submit_intent(ledger, attempt)
    updated = ledger.get_account(attempt.account_id)
    assert updated[M]["state"] == "reauth_required"
    assert (updated[M]["observation"]["code"], updated[M]["observation"]["http_status"]) == (code, status_code)
    assert updated["access_token"] == startup.account["access_token"]
    assert updated[M]["credential_revision"] == startup.account[M]["credential_revision"]
    assert not finish_generation(ledger, attempt, "not_sent", worker_exited=False)
    assert finish_generation(ledger, attempt, "not_sent", worker_exited=True)
    assert pending_generations(ledger) == []
    assert claim_generation(ledger, attempt.account_id, status.expires_at) is None


@pytest.mark.parametrize(("status", "payload"), [
    (401, '{"error":"invalid_client"}'),
    (400, '{"error":"invalid_grant","error":"invalid_grant"}'),
    (400, '{"error":"invalid_grant","access_token":"fixture-ambiguous"}'),
    (403, '{"error":"token_revoked"}'),
    (None, None),
])
def test_indeterminate_oauth_outcome_keeps_reservation(transport, monkeypatch, status, payload):
    startup, work = transport
    ledger, attempt = startup.ledger, startup.attempt

    def respond():
        if status is None:
            raise TimeoutError("fixture timeout")
        return SimpleNamespace(status_code=status, text=payload, headers={})

    _oauth(monkeypatch, startup, respond)
    with pytest.raises(UpstreamIssue):
        http_upstream.refresh_if_due(work)
    assert generation_status(ledger, attempt).refresh_pending
    assert not finish_generation(ledger, attempt, "not_sent", worker_exited=True)
    assert pending_generations(ledger) == [attempt]
    assert ledger.get_account(attempt.account_id) == startup.account


@pytest.mark.parametrize("revoke", [False, True])
def test_old_oauth_rejection_preserves_pending_replacement_or_revoke(transport, monkeypatch, revoke):
    startup, work = transport
    ledger, attempt = startup.ledger, startup.attempt
    replacement = command(2, reason="reauthorize")
    replacement["credentials"]["expected_email"] = "synthetic@example.test"

    def respond():
        assert receive(ledger, "source", 7, replacement, DIGEST)[0] == 202
        if revoke:
            from cgimg.http_managed_schema import ProtocolError
            with pytest.raises(ProtocolError, match="account_store_unavailable"):
                receive(ledger, "source", 7, command(3, "paused", "operator_pause"), DIGEST)
        return SimpleNamespace(status_code=400, text='{"error":"invalid_grant"}', headers={})

    _oauth(monkeypatch, startup, respond)
    with pytest.raises(UpstreamIssue, match="invalid_grant"):
        http_upstream.refresh_if_due(work)
    pending = ledger.get_account(attempt.account_id)[M]
    assert pending["state"] == "draining"
    assert pending["pending"] == replacement["credentials"]
    assert pending["observation"]["managed_revision"] == 1
    assert claim_quota_recheck(ledger) is None
    assert finish_generation(ledger, attempt, "not_sent", worker_exited=True)
    settled = ledger.get_account(attempt.account_id)[M]
    assert settled["state"] == ("paused" if revoke else "pending_validation")
    assert (claim_quota_recheck(ledger) is None) is revoke


def test_rejection_write_failure_keeps_unresolved_oauth(transport, monkeypatch):
    startup, work = transport
    ledger, attempt = startup.ledger, startup.attempt
    with ledger._transaction(write=True) as db:
        db.execute("""
            CREATE TRIGGER fail_refresh BEFORE UPDATE OF refresh_completed_at ON generation_attempts
            BEGIN SELECT RAISE(ABORT, 'fixture rejection write failure'); END
        """)
    _oauth(monkeypatch, startup, lambda: SimpleNamespace(
        status_code=400, text='{"error":"invalid_grant"}', headers={}))
    with pytest.raises(LedgerUnavailable):
        http_upstream.refresh_if_due(work)
    assert ledger.get_account(attempt.account_id) == startup.account
    assert generation_status(ledger, attempt).refresh_pending
    assert not finish_generation(ledger, attempt, "not_sent", worker_exited=True)
