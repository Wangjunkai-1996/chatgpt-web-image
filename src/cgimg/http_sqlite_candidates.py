"""Read generation candidates without acquiring a SQLite writer transaction."""
from collections import Counter
from dataclasses import dataclass, field
from hashlib import sha256
from math import isfinite
import sqlite3
import time

from cgimg.http_capacity import RequestDeadlineExceeded, candidate_exclusion, positive_quota_hint
from cgimg.http_image_cooldown import BLOCK_REASON
from cgimg.http_managed_schema import M, _binding_aliases
from cgimg.http_quota_freshness import active_binding, quota_block_reason
from cgimg.http_sqlite_ledger import LedgerUnavailable, _decode_account
from cgimg.http_sqlite_schema import DISPATCH_CANDIDATE


@dataclass(frozen=True)
class GenerationCandidate:
    account_id: str
    aliases: frozenset[str] = field(repr=False)


_TRIAL_ALIAS = """
    SELECT 1 FROM aliases AS own
    JOIN aliases AS bound ON bound.alias = own.alias
    JOIN accounts AS managed ON managed.id = bound.account_id
    WHERE own.account_id = {account_id}
      AND managed.source_instance IS NOT NULL
      AND json_extract(managed.payload, '$._cgimg_managed.state') <> 'removed'
      AND json_type(managed.payload, '$._cgimg_managed.image_poll_cooldown_until') IS NOT NULL
"""
_OWN_LEASE = "EXISTS (SELECT 1 FROM reservations WHERE account_id = accounts.id)"
_HELD_ALIAS = """EXISTS (
    SELECT 1 FROM aliases JOIN held_aliases USING (alias) WHERE aliases.account_id = accounts.id
)"""
_TRIAL_BLOCK = f"(source_instance IS NULL AND EXISTS ({_TRIAL_ALIAS.format(account_id='accounts.id')}))"
_POSITIVE_QUOTA = f"""
    CASE WHEN source_instance IS NOT NULL
        THEN json_type(payload, '$.{M}.quota_remaining') IS 'integer'
            AND json_extract(payload, '$.{M}.quota_remaining') > 0
        ELSE json_type(payload, '$.last_quota') IS 'integer'
            AND json_extract(payload, '$.last_quota') > 0
    END
"""
_CANDIDATE_ROWS = f"""
    FROM accounts INDEXED BY dispatch_candidate_ordinal
    WHERE {DISPATCH_CANDIDATE}
      AND NOT {_OWN_LEASE} AND NOT {_HELD_ALIAS} AND NOT {_TRIAL_BLOCK}
    ORDER BY ordinal
"""
_CANDIDATES = "SELECT accounts.id, accounts.payload " + _CANDIDATE_ROWS
_RANKED_CANDIDATES = f"SELECT accounts.id, accounts.payload, {_POSITIVE_QUOTA} " + _CANDIDATE_ROWS
_EVIDENCE_ROWS = f"""
    SELECT id, payload, {_OWN_LEASE}, {_HELD_ALIAS}, {_TRIAL_BLOCK} FROM accounts
"""
_STATISTIC_KEYS = ("configured_rows", "candidate_rows", "eligible_rows", "positive_quota_rows",
                   "excluded_rows", "sampled_at")


def draining_binding(managed):
    return (managed["state"] == "draining" and managed["desired_state"] == "active"
            and not managed["terminal_blocked"] and 0 < managed["active_revision"] < managed["accepted_revision"])


def _has_token(account):
    return bool(str(account.get("access_token") or "").strip())


def _is_configured(account):
    managed = account.get(M)
    return managed["state"] != "removed" if managed else _has_token(account)


def _generation_eligible(account, now, *, owned_attempt=False):
    if not _has_token(account) or candidate_exclusion(account, set(), now, set()):
        return False
    if managed := account.get(M):
        if owned_attempt and draining_binding(managed):
            # Evaluate the already-reserved active revision while validating the quota guards.
            managed = {**managed, "state": "ready", "accepted_revision": managed["active_revision"]}
            account = {**account, M: managed}
        return (managed["state"] == "ready" and active_binding(managed)
                and quota_block_reason(account, now) is None)
    return True


def dispatch_readiness(ledger):
    """Return whether the ledger is configured and its distinct eligible count."""
    with ledger._transaction() as db:
        now = time.time()
        used = set()
        eligible = 0
        for account_id, payload in db.execute(_CANDIDATES):
            account = _decode_account(payload, account_id)
            if _generation_eligible(account, now):
                aliases = _binding_aliases(account)
                if aliases.isdisjoint(used):
                    used.update(aliases)
                    eligible += 1
        configured = bool(eligible) or any(
            _is_configured(_decode_account(payload, account_id))
            for account_id, payload in db.execute("SELECT id, payload FROM accounts")
        )
    return configured, eligible


def eligible_account_digest(db, account_id, now, expected_aliases=None, *, expected_access_token=None,
                            owned_attempt=False):
    """Recheck a candidate from the caller's claim or submit transaction."""
    selected = db.execute("SELECT payload FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if selected is None:
        return None
    payload, = selected
    row = _decode_account(payload, account_id)
    if (not _generation_eligible(row, now, owned_attempt=owned_attempt)
            or (expected_access_token is not None and row["access_token"] != expected_access_token)):
        return None
    if M not in row and db.execute(_TRIAL_ALIAS.format(account_id="?") + " LIMIT 1", (account_id,)).fetchone():
        return None
    if expected_aliases is not None:
        aliases = _binding_aliases(row)
        if aliases != expected_aliases:
            return None
        persisted = {alias for alias, in db.execute("SELECT alias FROM aliases WHERE account_id = ?", (account_id,))}
        if aliases != persisted:
            raise LedgerUnavailable("SQLite account aliases do not match account binding")
    # Bind authorization to the complete account state, including its credential revision.
    return sha256(payload.encode()).hexdigest(), row.get(M, {}).get("quota_remaining") == 1


def _empty_candidate_statistics(db, now, excluded_aliases, rejected_aliases, active_account_ids, check_budget,
                                decoded_rows):
    configured = candidates = positive = 0
    excluded = Counter()
    for account_id, payload, leased, aliased, trial in db.execute(_EVIDENCE_ROWS):
        check_budget()
        # Candidate validation and diagnostics see the same SQLite snapshot.
        account = decoded_rows.get(account_id)
        if account is None:
            account = _decode_account(payload, account_id)
        managed = account.get(M)
        is_configured = _is_configured(account)
        if managed and not is_configured:
            continue
        configured += is_configured
        if managed and (reason := quota_block_reason(account, now)):
            excluded[reason] += 1
        elif managed and (managed["state"] != "ready" or not active_binding(managed)):
            excluded["account_not_ready"] += 1
        elif not _has_token(account):
            excluded["missing_token"] += 1
        elif trial:
            excluded[BLOCK_REASON] += 1
        else:
            candidates += 1
            positive += positive_quota_hint(account)
            aliases = _binding_aliases(account)
            if not aliases.isdisjoint(rejected_aliases):
                excluded["pre_submission_rejected"] += 1
            elif account_id in active_account_ids:
                excluded["active_worker"] += 1
            elif not aliases.isdisjoint(excluded_aliases):
                excluded["alias_conflict"] += 1
            elif leased:
                excluded["other_lease"] += 1
            elif aliased:
                excluded["alias_conflict"] += 1
            elif reason := candidate_exclusion(account, set(), now, set()):
                excluded[reason] += 1
    return dict(configured_rows=configured, candidate_rows=candidates, eligible_rows=0,
                positive_quota_rows=positive, excluded_rows=dict(excluded), sampled_at=now)


def select_generation_candidates(ledger, limit, *, deadline, excluded_aliases=(), rejected_aliases=(),
                                 active_account_ids=(), last_used=None, clock=time.time,
                                 monotonic=time.monotonic, statistics=None):
    """Return ordered, disjoint candidates from one snapshot. The caller still claims them.

    Raises LedgerBusy on SQLite contention and RequestDeadlineExceeded upon budget exhaustion.
    An empty successful read populates the optional statistics dict with aggregate counts.
    """
    if type(limit) is not int or limit < 1 or not isfinite(deadline):
        raise ValueError("Invalid candidate selection limit or deadline")

    def check_budget():
        if monotonic() >= deadline:
            raise RequestDeadlineExceeded("SQLite candidate selection deadline expired")

    if statistics is not None:
        for key in _STATISTIC_KEYS:
            statistics.pop(key, None)
    check_budget()
    excluded_aliases = set(excluded_aliases)
    rejected_aliases = set(rejected_aliases)
    active_account_ids = set(active_account_ids)
    blocked_aliases = excluded_aliases | rejected_aliases
    last_used = dict(last_used or ())
    check_budget()
    failure_statistics = None
    selected = []
    decoded_rows = {} if statistics is not None else None
    with ledger._transaction() as db:
        now = clock()
        db.set_progress_handler(lambda: monotonic() >= deadline, 1000)
        try:
            rows = db.execute(_RANKED_CANDIDATES).fetchall()
            # Match positive_quota_hint and retain ledger order for equal priorities.
            # Validate candidates as they are visited. The write-side claim verifies the chosen account again.
            rows.sort(key=lambda row: (not row[2], last_used.get(row[0], 0)))
            for account_id, payload, _ in rows:
                check_budget()
                account = _decode_account(payload, account_id)
                if decoded_rows is not None:
                    decoded_rows[account_id] = account
                if account_id in active_account_ids or not _generation_eligible(account, now):
                    continue
                aliases = _binding_aliases(account)
                if aliases.isdisjoint(blocked_aliases):
                    selected.append(GenerationCandidate(account_id, frozenset(aliases)))
                    blocked_aliases.update(aliases)
                    if len(selected) == limit:
                        break
            if not selected and statistics is not None:
                failure_statistics = _empty_candidate_statistics(db, now, excluded_aliases, rejected_aliases,
                                                                 active_account_ids, check_budget, decoded_rows)
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT:
                check_budget()
            raise
        finally:
            db.set_progress_handler(None, 0)

    check_budget()
    if failure_statistics is not None:
        statistics.update(failure_statistics)
    return selected
