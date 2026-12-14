"""Verify indexed, bounded selection from one SQLite account snapshot."""
from contextlib import closing
import sqlite3
import time

import pytest

from cgimg import http_accounts, http_sqlite_candidates as candidates
from cgimg.http_accounts import ID_FIELD
from cgimg.http_capacity import RequestDeadlineExceeded, candidate_exclusion, positive_quota_hint
from cgimg.http_managed_schema import M, timestamp
from cgimg.http_sqlite_generation import claim_generation, finish_generation, record_submit_intent
from cgimg.http_sqlite_ledger import LedgerBusy, SqliteLedger, _reserve_aliases, initialize_isolated
from tests.test_http_sqlite_usage import scenario


def _row(account_id, **fields):
    return {ID_FIELD: account_id, "access_token": f"synthetic-{account_id}", **fields}


def _select(ledger, now, limit=10, **options):
    return candidates.select_generation_candidates(ledger, limit, deadline=time.monotonic() + 1,
                                                   clock=lambda: now, **options)


def test_eligibility_order_and_excluded_aliases_match_json_snapshot(scenario, monkeypatch):
    ledger, managed, now = scenario
    rows = [managed, _row("positive-first", last_quota=2), _row("positive-second", last_quota=1),
            _row("cooldown", restore_at=timestamp(now + 40), last_quota=5),
            _row("refresh", refresh_error_at=now - 1), _row("missing", access_token=" "),
            _row("first", user_id="shared"), _row("second", user_id="shared"), _row("plain"),
            _row("exclude", user_id="excluded", last_quota=4)]
    http_accounts._save_all(rows)
    for row in rows:
        ledger.insert_account(row)
    monkeypatch.setattr(http_accounts.time, "time", lambda: now)
    last_used = {managed[ID_FIELD]: 10, "positive-first": 20}
    excluded = {"identity:excluded"}
    pool = http_accounts.read_dispatch_pool()
    expected, used = [], set()
    for row in sorted(pool.candidates, key=lambda row: (not positive_quota_hint(row), last_used.get(row[ID_FIELD], 0))):
        aliases = http_accounts.account_aliases(row)
        if not candidate_exclusion(row, aliases, now, used, rejected=excluded):
            expected.append(row[ID_FIELD])
            used.update(aliases)
    assert expected == ["positive-second", managed[ID_FIELD], "positive-first", "first", "plain"]
    actual = _select(ledger, now, excluded_aliases=excluded, last_used=last_used)
    assert [entry.account_id for entry in actual] == expected
    visited = []
    binding_aliases = candidates._binding_aliases

    def track_aliases(account):
        visited.append(account[ID_FIELD])
        return binding_aliases(account)

    monkeypatch.setattr(candidates, "_binding_aliases", track_aliases)
    limited = _select(ledger, now, 2, excluded_aliases=excluded, last_used=last_used,
                      rejected_aliases={"id:positive-second"})
    assert limited == actual[1:3]
    assert visited == ["positive-second", "exclude", managed[ID_FIELD], "positive-first"]
    assert "token:" not in repr(actual)


def test_persisted_alias_reservations_are_visible_only_after_commit(tmp_path):
    ledger = initialize_isolated(tmp_path / "isolation", "batch")
    reader = SqliteLedger.open_readonly(ledger.path.parent, ledger.identity)
    ledger.insert_account(_row("owner", user_id="shared"))
    ledger.insert_account(_row("alias", user_id="shared"))
    now = time.time()
    with ledger._transaction(write=True) as db:
        _reserve_aliases(db, "owner", "reserved")
        assert [entry.account_id for entry in _select(reader, now)] == ["owner"]
    assert _select(reader, now) == []
    assert ledger.release_reservation("owner", "reserved")
    assert [entry.account_id for entry in _select(reader, now)] == ["owner"]


def test_trial_alias_is_checked_on_read_claim_and_submit(scenario):
    ledger, managed, now = scenario
    ledger.insert_account(managed)
    ledger.insert_account(_row("alias", email=managed[M]["email"].upper()))
    attempt = claim_generation(ledger, "alias", now + 30, clock=lambda: now + 1)
    assert attempt is not None
    with ledger._transaction(write=True) as db:
        db.execute("UPDATE accounts SET payload=json_set(payload, '$._cgimg_managed.image_poll_cooldown_until', ?)"
                   " WHERE id=?", (timestamp(now - 1), managed[ID_FIELD]))
    assert not record_submit_intent(ledger, attempt, clock=lambda: now + 2)
    assert finish_generation(ledger, attempt, "not_sent", worker_exited=True, clock=lambda: now + 2)
    assert claim_generation(ledger, "alias", now + 30, clock=lambda: now + 2) is None
    assert [entry.account_id for entry in _select(ledger, now + 2)] == [managed[ID_FIELD]]


def test_partial_index_skips_removed_managed_rows_and_selects_fresh_last_image(scenario, monkeypatch):
    ledger, managed, now = scenario
    managed[M]["quota_remaining"] = 1
    ledger.insert_account(managed)
    removed = {**managed, ID_FIELD: "removed", M: {**managed[M], "account_id": 100, "state": "removed"}}
    removed.pop("access_token")
    removed.pop("refresh_token")
    ledger.insert_account(removed)
    decoded, decode = [], candidates._decode_account

    def track(payload, account_id):
        decoded.append(account_id)
        return decode(payload, account_id)

    monkeypatch.setattr(candidates, "_decode_account", track)
    assert [entry.account_id for entry in _select(ledger, now)] == [managed[ID_FIELD]]
    assert decoded == [managed[ID_FIELD]]
    with ledger._transaction() as db:
        plan = db.execute("EXPLAIN QUERY PLAN " + candidates._RANKED_CANDIDATES).fetchall()
    assert any("dispatch_candidate_ordinal" in str(step) for step in plan)


def test_selection_ranks_before_validating_a_bounded_number_of_accounts(scenario, monkeypatch):
    ledger, managed, now = scenario
    ledger.insert_account(_row("bool", last_quota=True))
    ledger.insert_account(_row("string", last_quota="4"))
    ledger.insert_account(_row("float", last_quota=4.0))
    ledger.insert_account(_row("integer", last_quota=4))
    ledger.insert_account(managed)
    for index in range(10):
        ledger.insert_account(_row(f"unused-{index}"))
    visited = []
    decode = candidates._decode_account

    def track_decode(payload, account_id):
        visited.append(account_id)
        return decode(payload, account_id)

    monkeypatch.setattr(candidates, "_decode_account", track_decode)
    selected = _select(ledger, now, limit=2, last_used={"integer": 1})
    assert [row.account_id for row in selected] == [managed[ID_FIELD], "integer"]
    assert visited == [managed[ID_FIELD], "integer"]
    assert [row.account_id for row in _select(ledger, now, limit=5)] == [
        "integer", managed[ID_FIELD], "bool", "string", "float",
    ]


def test_no_candidate_timeout_and_busy_are_distinct(tmp_path):
    ledger = initialize_isolated(tmp_path / "isolation", "batch")
    now = time.time()
    assert _select(ledger, now) == []
    with pytest.raises(RequestDeadlineExceeded):
        candidates.select_generation_candidates(ledger, 1, deadline=0)
    with closing(sqlite3.connect(ledger.path, isolation_level=None, timeout=0)) as db:
        db.execute("PRAGMA locking_mode=EXCLUSIVE")
        db.execute("BEGIN EXCLUSIVE")
        with pytest.raises(LedgerBusy):
            _select(ledger, now)


def test_query_interrupt_is_a_deadline_not_an_empty_result(tmp_path, monkeypatch):
    ledger = initialize_isolated(tmp_path / "isolation", "batch")
    for index in range(100):
        ledger.insert_account(_row(str(index)))

    def unexpected_decode(*_args):
        pytest.fail("Expired SQL read reached candidate decoding")

    monkeypatch.setattr(candidates, "_decode_account", unexpected_decode)
    ticks = iter([0, 0, 1, 1])
    with pytest.raises(RequestDeadlineExceeded):
        candidates.select_generation_candidates(ledger, 1, deadline=1, monotonic=lambda: next(ticks, 1))


def test_claim_fences_alias_changes_since_selection(tmp_path):
    ledger = initialize_isolated(tmp_path / "isolation", "batch")
    ledger.insert_account(_row("candidate", user_id="first"))
    now = time.time()
    old, = _select(ledger, now)
    with ledger._transaction(write=True) as db:
        db.execute("UPDATE accounts SET payload=json_set(payload, '$.user_id', 'second')")
        db.execute("UPDATE aliases SET alias='identity:second' WHERE alias='identity:first'")
    assert claim_generation(ledger, old.account_id, now + 10, expected_aliases=old.aliases) is None
    fresh, = _select(ledger, now)
    assert claim_generation(ledger, fresh.account_id, now + 10, expected_aliases=fresh.aliases) is not None
