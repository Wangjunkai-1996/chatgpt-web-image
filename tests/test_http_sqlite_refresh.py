"""Exercise rotation using isolated ledgers and synthetic credentials."""
from dataclasses import replace

import pytest

from cgimg import http_upstream
from cgimg.http_account_proof import Proof
from cgimg.http_accounts import ID_FIELD
from cgimg.http_managed_outcome import UpstreamIssue
from cgimg.http_managed_schema import M, _binding_aliases
from cgimg.http_quota_freshness import quota_checked_at
from cgimg.http_sqlite_generation import (
    claim_generation, finish_generation, generation_status, pending_generations, record_submit_intent,
)
from cgimg.http_sqlite_ledger import LedgerUnavailable, SqliteLedger
from cgimg.http_sqlite_refresh import complete_refresh, reserve_refresh
from tests.test_http_sqlite_usage import _claim, scenario


_NEW = {"access_token": "synthetic-next-access", "refresh_token": "synthetic-next-refresh",
        "id_token": "synthetic-next-id", "expires_in": 3600}
_PROOF = Proof("synthetic-id", "SYNTHETIC@example.test", "personal", None, None)


def test_verified_refresh_updates_credential_version_and_preserves_identity_hold(scenario):
    ledger, row, now = scenario
    attempt = _claim(ledger, row, now)
    ledger.insert_account({ID_FIELD: "original-token-alias", "access_token": row["access_token"]})
    old_aliases = _binding_aliases(row)
    reserve = lambda attempt, access: reserve_refresh(
        ledger, attempt, expected_access_token=access, clock=lambda: now + 2)
    assert reserve(replace(attempt, lease_id="wrong"), row["access_token"]) is None
    assert reserve(attempt, "wrong-access") is None
    assert not complete_refresh(ledger, attempt, _NEW, _PROOF, clock=lambda: now + 2)
    reservation = reserve(attempt, row["access_token"])
    assert reservation.refresh_token == row["refresh_token"]
    assert reservation.expected_identity == {
        "user_id": _PROOF.user_id, "email": row[M]["email"], "workspace_id": _PROOF.workspace_id}
    assert reservation.expires_at == now + 120
    assert row["refresh_token"] not in repr(reservation)
    assert reserve(attempt, row["access_token"]) is None
    assert generation_status(ledger, attempt).refresh_pending
    assert not record_submit_intent(ledger, attempt, clock=lambda: now + 3)
    assert complete_refresh(ledger, attempt, _NEW, _PROOF, clock=lambda: now + 4)
    assert not complete_refresh(ledger, attempt, _NEW, _PROOF, clock=lambda: now + 4)
    assert reserve(attempt, _NEW["access_token"]) is None
    assert not generation_status(ledger, attempt).refresh_pending

    updated = ledger.get_account(attempt.account_id)
    assert all(updated[key] == _NEW[key] for key in ("access_token", "refresh_token", "id_token"))
    assert "expires_in" not in updated
    assert updated[M]["credential_revision"] == row[M]["credential_revision"] + 1
    assert quota_checked_at(updated[M]) == quota_checked_at(row[M])
    new_aliases = _binding_aliases(updated)
    with ledger._transaction() as db:
        assert set(db.execute("SELECT alias FROM aliases WHERE account_id = ?", (attempt.account_id,))) == {
            (alias,) for alias in new_aliases}
        assert set(db.execute("SELECT alias FROM held_aliases WHERE account_id = ?", (attempt.account_id,))) == {
            (alias,) for alias in old_aliases | new_aliases}
    assert claim_generation(ledger, "original-token-alias", now + 60, clock=lambda: now + 5) is None
    assert not record_submit_intent(ledger, attempt, expected_access_token=row["access_token"],
                                    clock=lambda: now + 5)
    assert record_submit_intent(ledger, attempt, expected_access_token=updated["access_token"],
                                clock=lambda: now + 5)


@pytest.mark.parametrize("refresh_started", [False, True])
def test_reopen_distinguishes_no_refresh_from_uncertain_refresh(scenario, refresh_started):
    ledger, row, now = scenario
    attempt = _claim(ledger, row, now)
    if refresh_started:
        # Expiry during the commit suppresses the grant and preserves the intent.
        assert reserve_refresh(ledger, attempt, expected_access_token=row["access_token"],
                               clock=iter((now + 119, now + 120)).__next__) is None
    reader = SqliteLedger.open_readonly(ledger.path.parent, ledger.identity)
    status = generation_status(reader, attempt)
    assert status.refresh_pending is refresh_started and status.submit_intent_at is None
    after_expiry = lambda: now + 121
    assert not complete_refresh(ledger, attempt, _NEW, _PROOF, clock=after_expiry)
    assert finish_generation(ledger, attempt, "not_sent", worker_exited=True,
                             clock=after_expiry) is not refresh_started
    assert pending_generations(reader) == ([attempt] if refresh_started else [])
    assert ledger.get_account(attempt.account_id) == row


@pytest.mark.parametrize("fault", ["identity_mismatch", "alias_conflict", "write_failure"])
def test_invalid_refresh_keeps_original_binding_and_aliases(scenario, fault):
    ledger, row, now = scenario
    attempt = _claim(ledger, row, now)
    proof = _PROOF
    expected_error = LedgerUnavailable
    if fault == "identity_mismatch":
        proof = replace(_PROOF, workspace_id="different-workspace")
        expected_error = UpstreamIssue
    elif fault == "alias_conflict":
        ledger.insert_account({ID_FIELD: "another-account", "access_token": _NEW["access_token"]})
    else:
        with ledger._transaction(write=True) as db:
            db.execute("""
                CREATE TRIGGER fail_refresh BEFORE UPDATE OF refresh_completed_at ON generation_attempts
                BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END
            """)
    assert reserve_refresh(ledger, attempt, expected_access_token=row["access_token"], clock=lambda: now + 2)
    with pytest.raises(expected_error):
        complete_refresh(ledger, attempt, _NEW, proof, clock=lambda: now + 3)
    assert ledger.get_account(attempt.account_id) == row
    assert pending_generations(ledger) == [attempt]
    assert generation_status(ledger, attempt).refresh_pending
    with ledger._transaction() as db:
        assert set(db.execute("SELECT alias FROM held_aliases WHERE account_id = ?", (attempt.account_id,))) == {
            (alias,) for alias in _binding_aliases(row)}


@pytest.mark.parametrize("missing", ["refresh_token", "user_id"])
def test_ordinary_refresh_requires_saved_credentials_and_stable_identity(scenario, missing, monkeypatch):
    ledger, _, now = scenario
    ordinary = {ID_FIELD: "ordinary-account", "user_id": "synthetic-id",
                "access_token": "ordinary-access", "refresh_token": "ordinary-refresh"}
    ordinary.pop(missing)
    attempt = _claim(ledger, ordinary, now)
    assert reserve_refresh(ledger, attempt, expected_access_token=ordinary["access_token"],
                           clock=lambda: now + 2) is None
    assert not generation_status(ledger, attempt).refresh_pending

    class OrdinaryWorker:
        def account(self):
            return ordinary, None

        def begin_refresh(self, token):
            pytest.fail("an ordinary account without credentials or identity must never start OAuth")

    monkeypatch.setattr(http_upstream, "SqliteTransportWork", OrdinaryWorker)
    monkeypatch.setattr(http_upstream.tokens, "_jwt_exp", lambda token: now)
    assert http_upstream.refresh_if_due(OrdinaryWorker()) == ordinary["access_token"]
    assert record_submit_intent(ledger, attempt, expected_access_token=ordinary["access_token"],
                                clock=lambda: now + 3)


@pytest.mark.parametrize("email", [None, "different@example.test"])
def test_ordinary_refresh_checks_saved_email_when_available(scenario, email):
    ledger, _, now = scenario
    ordinary = {ID_FIELD: "ordinary-account", "user_id": _PROOF.user_id, "access_token": "ordinary-access",
                "refresh_token": "ordinary-refresh"}
    if email is not None:
        ordinary["email"] = email
    attempt = _claim(ledger, ordinary, now)
    assert reserve_refresh(ledger, attempt, expected_access_token=ordinary["access_token"], clock=lambda: now + 2)
    proof = replace(_PROOF, workspace_id="")
    if email is None:
        assert complete_refresh(ledger, attempt, _NEW, proof, clock=lambda: now + 3)
        assert ledger.get_account(attempt.account_id)["access_token"] == _NEW["access_token"]
    else:
        with pytest.raises(UpstreamIssue, match="identity_mismatch"):
            complete_refresh(ledger, attempt, _NEW, proof, clock=lambda: now + 3)
        assert ledger.get_account(attempt.account_id) == ordinary
        assert generation_status(ledger, attempt).refresh_pending
