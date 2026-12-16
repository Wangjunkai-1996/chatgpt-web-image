"""Historical statistics use a single read snapshot and expose no account rows."""
from datetime import UTC, datetime
import json

import pytest
from fastapi.testclient import TestClient

from cgimg import http_api, http_sqlite_readonly as report
from cgimg.http_managed_schema import MAX_INT
from cgimg.http_management_api import Settings
from tests.test_http_sqlite_readonly_api import acceptance  # noqa: F401

REPORT = "/internal/accounts?source_instance=auth-test&report=statistics"


def insert(ledger, *records):
    with ledger._transaction(write=True) as db:
        for i, record in enumerate(records, 1):
            fields = {"source_instance": "auth-test", "account_id": i, "state": "ready",
                      "desired_state": "active", **record}
            fields.update(accepted_revision=1, active_revision=1, credential_revision=1, terminal_blocked=False,
                          permanent=False, operation_id="00000000-0000-0000-0000-000000000001",
                          usage_revision=0, quota_reset_at=None, quota_total=None, last_used_at=None,
                          recent_usage=[], cycle_success_ranges=[])
            payload = {"_cgimg_http_id": f"test-{i}", "_cgimg_managed": fields}
            db.execute("INSERT INTO accounts (payload) VALUES (?)", (json.dumps(payload),))


def test_statistics_snapshot(acceptance, monkeypatch):
    ledger, headers = acceptance
    with TestClient(http_api.application()) as client:
        def check(accounts, recorded, unknown):
            response = client.get(REPORT, headers=headers)
            assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
            body = response.json()
            assert datetime.fromisoformat(body.pop("as_of")).tzinfo == UTC
            assert body == {"source_instance": "auth-test", "target_instance": "image-test",
                            "accounts": accounts, "recorded_quota": recorded, "unknown_quota": unknown}

        check(0, 0, 0)
        insert(ledger, {"quota_remaining": 3}, {"quota_remaining": 5}, {"quota_remaining": 0}, {},
               {"quota_remaining": None}, {"quota_remaining": True}, {"quota_remaining": -1},
               {"state": "removed", "quota_remaining": 12}, {"desired_state": "removed"},
               {"source_instance": "another", "quota_remaining": 4})
        with monkeypatch.context() as during:
            stamp = report.timestamp

            def mutate(**kwargs):
                # The read transaction has verified ledger identity, so its WAL snapshot is pinned.
                with ledger._transaction(write=True) as db:
                    db.execute("DELETE FROM accounts WHERE id = 'test-1'")
                    db.execute("""UPDATE accounts SET payload = json_set(
                        payload, '$._cgimg_managed.quota_remaining', 4,
                            '$._cgimg_managed.usage_revision', 1) WHERE id = 'test-2'""")
                return stamp(**kwargs)

            during.setattr(report, "timestamp", mutate)
            check(7, 8, 4)
        check(6, 4, 4)
        monkeypatch.setattr(report, "_STATISTICS_TIMEOUT", 0)
        failed = client.get(REPORT, headers=headers)
        assert failed.status_code == 503 and failed.json() == {"code": "account_store_unavailable"}


def test_statistics_only_for_authorized_sqlite_requests(acceptance):
    _, headers = acceptance
    with TestClient(http_api.application()) as client:
        assert client.get(REPORT).status_code == 401
        assert client.get(REPORT.replace("auth-test", "another"), headers=headers).status_code == 403
        for suffix in ("&report=statistics", "&account_id=1", "&limit=1&after_account_id=0"):
            assert client.get(REPORT + suffix, headers=headers).status_code == 400
    settings = Settings("m" * 32, "auth-test", "image-test", None)
    legacy = TestClient(http_api.create_app("p" * 32, management=settings))
    assert legacy.get(REPORT, headers=headers).status_code == 400


def test_statistics_exclude_uncertain_and_invalid_balances(acceptance):
    ledger, headers = acceptance
    insert(ledger,
           {"quota_remaining": 0, "usage_balance_uncertain": False},
           {"state": "paused", "desired_state": "paused", "quota_remaining": 2},
           {"state": "pending_validation", "quota_remaining": 3},
           {"quota_remaining": 100, "usage_balance_uncertain": True},
           {"quota_remaining": 100, "usage_balance_uncertain": "false"},
           {"quota_remaining": 100, "usage_balance_uncertain": 0},
           {"quota_remaining": 100, "usage_balance_uncertain": None},
           {"quota_remaining": "4"}, {"quota_remaining": 4.0},
           {"quota_remaining": MAX_INT + 1})
    with TestClient(http_api.application()) as client:
        result = client.get(REPORT, headers=headers)
        assert result.status_code == 200
        data = result.json()
        assert (data["accounts"], data["recorded_quota"], data["unknown_quota"]) == (10, 5, 7)


@pytest.mark.parametrize("size", [1154, 2308])
def test_statistics_large_ledger(acceptance, size):
    ledger, headers = acceptance
    insert(ledger, *({"quota_remaining": 3} for _ in range(size)))
    with TestClient(http_api.application()) as client:
        for remaining in (3, 2, 1):
            if remaining < 3:
                with ledger._transaction(write=True) as db:
                    db.execute("""UPDATE accounts SET payload = json_set(
                        payload, '$._cgimg_managed.quota_remaining', ?,
                        '$._cgimg_managed.usage_revision', ?) WHERE source_account_id = ?""",
                               (remaining, remaining - 1, size))
            result = client.get(REPORT, headers=headers)
            assert result.status_code == 200 and len(result.content) < 512
            data = result.json()
            assert (data["accounts"], data["recorded_quota"], data["unknown_quota"]) == (
                size, 3 * (size - 1) + remaining, 0)
