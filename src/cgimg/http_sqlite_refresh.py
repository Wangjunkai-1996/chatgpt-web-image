"""Refresh verified credentials without losing an uncertain OAuth attempt."""
from dataclasses import dataclass, field
import time

from cgimg.http_account_proof import Proof
from cgimg.http_managed_lease import Work
from cgimg.http_managed_outcome import UpstreamIssue, _observe, _same_binding
from cgimg.http_managed_schema import CREDENTIAL_FIELDS, M, _binding_aliases, nonblank, safe_int
from cgimg.http_quota_freshness import active_binding, quota_checked_at
from cgimg.http_sqlite_candidates import draining_binding
from cgimg.http_sqlite_generation import _timestamp
from cgimg.http_sqlite_ledger import LedgerUnavailable
from cgimg.http_sqlite_usage import _bound_account, _write_account


@dataclass(frozen=True)
class RefreshReservation:
    refresh_token: str = field(repr=False)
    expected_identity: dict[str, str] = field(repr=False)
    expires_at: float


def ordinary_refresh_identity(account):
    """Return the identity stored by the ordinary account's login or probe."""
    user_id, email = account.get("user_id"), account.get("email")
    if not nonblank(account.get("refresh_token")) or not nonblank(user_id):
        return None
    identity = {"user_id": user_id.strip()}
    if nonblank(email):
        identity["email"] = email.strip()
    return identity


def _reserved_account(db, attempt, now, *, completing=False):
    selected = db.execute("""
        SELECT g.account_digest, g.expires_at, g.refresh_intent_at
        FROM generation_attempts AS g
        JOIN reservations AS r ON (r.attempt_id, r.account_id, r.lease_id) = (g.id, g.account_id, g.lease_id)
        WHERE (g.id, g.account_id, g.lease_id) = (?, ?, ?)
          AND g.claimed_at <= ? AND g.expires_at > ?
          AND g.submit_intent_at IS NULL AND g.preflight_completed_at IS NULL
          AND g.outcome IS NULL AND g.refresh_completed_at IS NULL
          AND (g.submission_blocked = 0 OR
              (? AND g.deferred_command IS NOT NULL AND g.refresh_intent_at IS NOT NULL))
    """, (*attempt._key(), now, now, completing)).fetchone()
    if selected is None:
        return None
    digest, expiry, intent = selected
    account = _bound_account(db, attempt, digest)
    if M in account:
        managed = account[M]
        if not (active_binding(managed) or draining_binding(managed)) or not nonblank(managed.get("email")):
            raise LedgerUnavailable("SQLite refresh requires a verified account binding")
        identity = {"user_id": managed["web_user_id"], "workspace_id": managed["workspace_id"],
                    "email": managed["email"]}
    else:
        identity = ordinary_refresh_identity(account)
        if identity is None:
            return None
    aliases = _binding_aliases(account)
    canonical = {alias for alias, in db.execute("SELECT alias FROM aliases WHERE account_id = ?",
                                                (attempt.account_id,))}
    held = {alias for alias, in db.execute("SELECT alias FROM held_aliases WHERE account_id = ?",
                                           (attempt.account_id,))}
    if aliases != canonical or aliases != held:
        raise LedgerUnavailable("SQLite refresh aliases do not match the account binding")
    return account, aliases, expiry, intent, identity


def reserve_refresh(ledger, attempt, *, expected_access_token, clock=time.time):
    """Grant a single OAuth send only after committing the original binding."""
    if not nonblank(expected_access_token):
        raise ValueError("Invalid SQLite refresh access token")
    with ledger._transaction(write=True) as db:
        now = _timestamp(clock())
        current = _reserved_account(db, attempt, now)
        if current is None:
            return None
        account, _, expiry, intent, identity = current
        if intent is not None or account["access_token"] != expected_access_token:
            return None
        db.execute("""
            UPDATE generation_attempts SET refresh_intent_at = ?
            WHERE (id, account_id, lease_id) = (?, ?, ?)
        """, (now, *attempt._key()))
        reservation = RefreshReservation(account["refresh_token"], identity, expiry)
    return reservation if _timestamp(clock()) < expiry else None


def reject_refresh(ledger, attempt, issue, *, clock=time.time):
    """Resolve an explicit OAuth rejection while keeping the attempt reserved until exit."""
    if (not isinstance(issue, UpstreamIssue)
            or (issue.kind, issue.stage, issue.endpoint) != ("auth_invalid", "refresh", "web_oauth_refresh")
            or type(issue.status) is not int or issue.status not in (400, 401)
            or issue.code not in ("invalid_grant", "token_revoked")):
        return False
    with ledger._transaction(write=True) as db:
        now = _timestamp(clock())
        current = _reserved_account(db, attempt, now, completing=True)
        if current is None:
            return False
        account, _, _, intent, _ = current
        if M not in account or intent is None or now < intent:
            return False
        managed = account[M]
        draining = draining_binding(managed)
        if not draining or managed["observation"] is None:
            work = Work(attempt.account_id, attempt.lease_id, managed["active_revision"],
                        managed["credential_revision"], "generate", managed["accepted_revision"],
                        managed["operation_id"])
            _observe(managed, work, issue, managed["web_user_id"], now=now)
        if not draining:
            managed.update(state="reauth_required", next_check_at=None)
        digest = _write_account(db, attempt, account)
        db.execute("""
            UPDATE generation_attempts
            SET refresh_completed_at = ?, account_digest = ?, submission_blocked = 1
            WHERE (id, account_id, lease_id) = (?, ?, ?)
        """, (now, digest, *attempt._key()))
    return True


def complete_refresh(ledger, attempt, fields, proof, *, clock=time.time):
    """Install credentials after proving their identity using the new access token."""
    if not isinstance(fields, dict):
        raise ValueError("Invalid SQLite refresh credentials")
    credentials = {key: fields[key] for key in CREDENTIAL_FIELDS if key in fields}
    if "access_token" not in credentials or not all(nonblank(value) for value in credentials.values()):
        raise ValueError("Invalid SQLite refresh credentials")
    if not isinstance(proof, Proof) or not all(nonblank(value) for value in (proof.user_id, proof.email)):
        raise ValueError("Invalid SQLite refresh identity proof")
    with ledger._transaction(write=True) as db:
        now = _timestamp(clock())
        # A management revoke may race an OAuth response that already rotated credentials.
        current = _reserved_account(db, attempt, now, completing=True)
        if current is None:
            return False
        account, old_aliases, _, intent, identity = current
        if intent is None or now < intent:
            return False
        if M in account:
            managed = account[M]
            if not _same_binding(managed, proof):
                raise UpstreamIssue("identity_conflict", "identity", "local_validation", "identity_mismatch")
            revision = managed["credential_revision"] + 1
            if not safe_int(revision, 1):
                raise LedgerUnavailable("Managed credential revision exhausted")
            if quota_checked_at(managed):
                managed["quota_checked_revision"] = [managed["active_revision"], revision]
            managed["credential_revision"] = revision
        else:
            email = identity.get("email")
            if proof.user_id != identity["user_id"] or (email is not None and proof.email.casefold() != email.casefold()):
                raise UpstreamIssue("identity_conflict", "identity", "local_validation", "identity_mismatch")
            account.update(saved_at=now, refresh_error_at=None)
        account.update(credentials)
        new_aliases = _binding_aliases(account)
        added = sorted(new_aliases - old_aliases)
        for alias in added:
            if db.execute("SELECT 1 FROM aliases WHERE alias = ? LIMIT 1", (alias,)).fetchone():
                raise LedgerUnavailable("SQLite refresh conflicts with another account alias")
            if db.execute("SELECT 1 FROM held_aliases WHERE alias = ?", (alias,)).fetchone():
                raise LedgerUnavailable("SQLite refresh conflicts with a reserved alias")
        db.executemany("INSERT INTO held_aliases (account_id, alias) VALUES (?, ?)",
                       ((attempt.account_id, alias) for alias in added))
        db.executemany("INSERT INTO aliases (account_id, alias) VALUES (?, ?)",
                       ((attempt.account_id, alias) for alias in added))
        db.executemany("DELETE FROM aliases WHERE account_id = ? AND alias = ?",
                       ((attempt.account_id, alias) for alias in sorted(old_aliases - new_aliases)))
        digest = _write_account(db, attempt, account)
        db.execute("""
            UPDATE generation_attempts SET refresh_completed_at = ?, account_digest = ?
            WHERE (id, account_id, lease_id) = (?, ?, ?)
        """, (now, digest, *attempt._key()))
    return True
