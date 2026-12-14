"""Capacity diagnostics from the same SQLite read as candidate selection."""
import time

import pytest

from cgimg import http_dispatch, http_sqlite_candidates as candidates
from cgimg.http_accounts import ID_FIELD
from cgimg.http_capacity import RequestDeadlineExceeded
from cgimg.http_capacity_evidence import safe_capacity
from cgimg.http_managed_schema import M, timestamp
from cgimg.http_sqlite_ledger import LedgerUnavailable, initialize_isolated
from tests.test_http_sqlite_usage import scenario


def _select(ledger, now, evidence, **kwargs):
    return candidates.select_generation_candidates(ledger, 5, deadline=time.monotonic() + 2,
                                                   clock=lambda: now, statistics=evidence, **kwargs)


def test_empty_selection_counts_all_configured_rows_and_exclusions(scenario, monkeypatch):
    ledger, paused, now = scenario
    paused[M].update(state="paused", desired_state="paused", next_check_at=None)
    ledger.insert_account(paused)
    for identifier, details in (
        ("held", {"user_id": "shared", "last_quota": 3}),
        ("alias", {"user_id": "shared"}),
        ("cooldown", {"restore_at": timestamp(now + 60), "last_quota": 4}),
        ("excluded", {"user_id": "external", "last_quota": 1}),
        ("missing", {"access_token": " "}),
    ):
        ledger.insert_account({ID_FIELD: identifier, "access_token": f"synthetic-{identifier}", **details})
    assert ledger.reserve_identity("held")
    decoded = []
    decode = candidates._decode_account

    def track_decode(payload, account_id):
        decoded.append(account_id)
        return decode(payload, account_id)

    monkeypatch.setattr(candidates, "_decode_account", track_decode)
    evidence = {"pool_lock_wait_ms": 1.0}
    assert _select(ledger, now, evidence, excluded_aliases={"identity:external"}) == []
    assert evidence == {
        "pool_lock_wait_ms": 1.0, "sampled_at": now,
        "configured_rows": 5, "candidate_rows": 4, "eligible_rows": 0, "positive_quota_rows": 3,
        "excluded_rows": {"account_not_ready": 1, "alias_conflict": 2, "other_lease": 1,
                          "quota_cooldown": 1, "missing_token": 1},
    }
    assert sorted(decoded) == sorted([paused[ID_FIELD], "held", "alias", "cooldown", "excluded", "missing"])
    assert safe_capacity(evidence)["excluded_rows"] == evidence["excluded_rows"]


def test_request_rejection_wins_over_a_held_alias_for_capacity_wait(tmp_path):
    ledger = initialize_isolated(tmp_path / "sqlite", "test")
    ledger.insert_account({ID_FIELD: "held", "access_token": "fixture", "user_id": "shared"})
    assert ledger.reserve_identity("held")
    evidence = {}
    assert _select(ledger, time.time(), evidence, rejected_aliases={"identity:shared"},
                   excluded_aliases={"identity:shared"}, active_account_ids={"held"}) == []
    assert evidence["excluded_rows"] == {"pre_submission_rejected": 1}
    assert not (evidence["excluded_rows"].keys() & http_dispatch._BUSY_ALTERNATIVES)
    capacity = http_dispatch.CapacityError("Pool has no eligible accounts", reason="no_eligible_accounts", **evidence)
    assert http_dispatch._quota_reselection_exhausted({"quota_zero": 1}, capacity)

    assert _select(ledger, time.time(), evidence, active_account_ids={"held"}) == []
    assert evidence["excluded_rows"] == {"active_worker": 1}


def test_statistics_share_the_empty_selection_snapshot(tmp_path, monkeypatch):
    ledger = initialize_isolated(tmp_path / "sqlite", "test")
    now = time.time()
    describe = candidates._empty_candidate_statistics

    def after_concurrent_commit(*args):
        ledger.insert_account({ID_FIELD: "new", "access_token": "synthetic"})
        return describe(*args)

    monkeypatch.setattr(candidates, "_empty_candidate_statistics", after_concurrent_commit)
    evidence = {}
    assert _select(ledger, now, evidence) == []
    assert evidence["configured_rows"] == evidence["candidate_rows"] == evidence["eligible_rows"] == 0
    assert [entry.account_id for entry in _select(ledger, now, evidence)] == ["new"]
    assert evidence == {}


def test_corrupt_ledger_and_deadline_do_not_leave_stale_empty_counts(tmp_path):
    ledger = initialize_isolated(tmp_path / "sqlite", "test")
    now = time.time()
    evidence = {}
    assert _select(ledger, now, evidence) == []
    assert evidence["configured_rows"] == 0
    with pytest.raises(RequestDeadlineExceeded):
        candidates.select_generation_candidates(ledger, 1, deadline=0, statistics=evidence)
    assert evidence == {}

    assert _select(ledger, now, evidence) == []
    with ledger._transaction(write=True) as db:
        db.execute("UPDATE ledger SET batch_id = 'other'")
    with pytest.raises(LedgerUnavailable, match="identity or schema mismatch"):
        _select(ledger, now, evidence)
    assert evidence == {}
