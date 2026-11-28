"""Persistent lease ownership, duplicate identities and restart boundaries."""
import copy
import json
import subprocess
import sys

import pytest

from cgimg import http_accounts as accounts
from cgimg import http_leases as leases

NOW = 1_800_000_000


@pytest.fixture
def rows(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(leases.time, "time", lambda: NOW)
    data = [{accounts.ID_FIELD: identity, "user_id": identity,
             "access_token": "access-" + identity, "refresh_token": "refresh-" + identity}
            for identity in ("first", "second")]
    accounts._save_all(data)
    return data


def read():
    return accounts._read_all()


def test_claim_preserves_accounts_and_rejects_same_account(rows):
    token = leases.claim_account("first", 1800)
    actual = read()
    expected = copy.deepcopy(rows)
    expected[0][leases.LEASE_FIELD] = {"id": token, "expires": NOW + 1800}
    assert actual == expected
    assert len(token) == 32
    with pytest.raises(leases.LeaseBusy):
        leases.claim_account("first", 1800)
    assert read() == expected
    second = leases.claim_account("second", 1800)
    assert second != token


@pytest.mark.parametrize("same", ["user_id", "email", "access_token", "refresh_token"])
def test_duplicate_identity_cannot_be_claimed(rows, same):
    rows[0][same] = "Shared@Example.test" if same == "email" else "same-value"
    rows[1][same] = "shared@example.test" if same == "email" else "same-value"
    accounts._save_all(rows)
    leases.claim_account("first", 1800)
    with pytest.raises(leases.LeaseBusy):
        leases.claim_account("second", 1800)


def test_expired_claim_can_be_replaced_and_old_owner_cannot_release(rows, monkeypatch):
    previous = leases.claim_account("first", 10)
    monkeypatch.setattr(leases.time, "time", lambda: NOW + 10)
    assert not leases.busy_aliases(read())
    current = leases.claim_account("first", 1800)
    assert current != previous
    leases.release_account("first", previous)
    assert read()[0][leases.LEASE_FIELD]["id"] == current
    leases.release_account("first", current)
    assert read() == rows


def test_release_requires_matching_account_and_token(rows):
    token = leases.claim_account("first", 1800)
    expected = read()
    for account_id, lease_id in (("second", token), ("missing", token),
                                  ("first", "other-owner"), ("first", "")):
        leases.release_account(account_id, lease_id)
    assert read() == expected
    leases.release_account("first", token)
    assert read() == rows
    leases.release_account("first", token)
    assert read() == rows


def test_missing_and_ambiguous_targets_fail_closed(rows):
    with pytest.raises(leases.LeaseBusy):
        leases.claim_account("missing", 1800)
    rows[1][accounts.ID_FIELD] = "first"
    accounts._save_all(rows)
    with pytest.raises(leases.LeaseBusy):
        leases.claim_account("first", 1800)
    assert read() == rows


@pytest.mark.parametrize("hint", [None, "bad", {}, {"id": "old"},
    {"id": "old", "expires": "tomorrow"}, {"id": "old", "expires": True},
    {"id": "old", "expires": float("nan")}, {"id": "old", "expires": float("inf")},
    {"id": "", "expires": NOW - 1}])
def test_malformed_lease_hints_are_conservatively_busy(rows, hint):
    rows[0][leases.LEASE_FIELD] = hint
    accounts._save_all(rows)
    assert accounts.account_aliases(rows[0]) <= leases.busy_aliases(read(), NOW)
    with pytest.raises(leases.LeaseBusy):
        leases.claim_account("first", 1800)


@pytest.mark.parametrize("duration", [0, -1, True, float("nan"), float("inf")])
def test_invalid_duration_never_changes_store(rows, duration):
    with pytest.raises(ValueError):
        leases.claim_account("first", duration)
    assert read() == rows


def test_fresh_process_observes_previous_process_lease(rows):
    token = leases.claim_account("first", 1800)
    code = """
from cgimg.http_leases import claim_account, LeaseBusy
try:
    claim_account('first', 1800)
except LeaseBusy:
    print('blocked')
else:
    raise AssertionError('lost persistent lease')
"""
    result = subprocess.run([sys.executable, "-c", code], capture_output=True,
                            text=True, check=True, timeout=5)
    assert result.stdout.strip() == "blocked"
    assert read()[0][leases.LEASE_FIELD]["id"] == token


def test_simultaneous_processes_claim_only_one_duplicate(rows):
    rows[1]["user_id"] = rows[0]["user_id"]
    accounts._save_all(rows)
    code = """
import sys
from cgimg.http_leases import claim_account, LeaseBusy
try:
    claim_account(sys.argv[1], 1800)
except LeaseBusy:
    print('busy')
else:
    print('claimed')
"""
    children = [subprocess.Popen([sys.executable, "-c", code, identity],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for identity in ("first", "second")]
    results = []
    try:
        for child in children:
            stdout, stderr = child.communicate(timeout=5)
            assert child.returncode == 0, stderr
            results.append(stdout.strip())
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()
    assert sorted(results) == ["busy", "claimed"]
    assert sum(leases.LEASE_FIELD in row for row in read()) == 1
