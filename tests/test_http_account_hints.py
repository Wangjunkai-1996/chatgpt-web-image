"""Identity deduplication and safe quota-hint reuse require no upstream probes."""
import base64
import json

import pytest

from cgimg.auth import reset_at, store
from cgimg.auth.pool import AccountPool
from cgimg.engine import account_wiring
from cgimg import http_accounts as accounts

NOW = 1_800_000_000


def jwt(**claims):
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return "e30." + payload + ".signature"


def test_aliases_cover_casefold_identity_claims_and_token_hashes():
    token = jwt(sub="auth0-user", **{"https://api.openai.com/auth": {"chatgpt_user_id": "user-id"}})
    aliases = accounts.account_aliases({accounts.ID_FIELD: "stable", "access_token": token,
                                       "email": "USER@Example.test"})
    assert {"id:stable", "identity:auth0-user", "identity:user-id", "email:user@example.test"} <= aliases
    assert aliases & accounts.account_aliases({"user_id": "user-id"})
    assert aliases & accounts.account_aliases({"email": "user@example.test"})
    assert aliases & accounts.account_aliases({"access_token": token})
    assert aliases & accounts.account_aliases({accounts.ID_FIELD: "stable", "access_token": "rotated"})
    assert not any(token in value for value in aliases)
    assert accounts.account_aliases({"access_token": "malformed"})


@pytest.fixture
def pool(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    store.save_accounts([{"access_token": jwt(exp=NOW + 3600), "last_quota": 3,
                          "probed_at": NOW - 10}])
    value = AccountPool(probe_fn=lambda row: pytest.fail("unexpected probe"), now_fn=lambda: NOW)
    monkeypatch.setattr(account_wiring, "_pool", value)
    monkeypatch.setattr(accounts.time, "time", lambda: NOW)
    return value


def test_recent_positive_hint_avoids_a_new_probe(pool):
    assert accounts.seed_pool_hint()
    assert pool.select() == pool._accounts[0]["access_token"]


@pytest.mark.parametrize("update", [
    {"probed_at": NOW - 301}, {"probed_at": NOW + 1}, {"probed_at": "bad"},
    {"last_quota": 0}, {"last_quota": True},
    {"restore_at": reset_at.to_iso(NOW + 30)}, {"refresh_error_at": NOW - 30},
    {"access_token": jwt(exp=NOW + 120)}, {"access_token": jwt(exp=NOW - 1)},
    {"access_token": "opaque"},
])
def test_stale_unavailable_or_expiring_hints_are_not_seeded(pool, update):
    pool._accounts[0].update(update)
    assert not accounts.seed_pool_hint()
    assert pool._active_token is None


@pytest.mark.parametrize("count", [0, 2])
def test_hint_seeding_requires_exactly_one_account(pool, count):
    pool._accounts = pool._accounts * count
    assert not accounts.seed_pool_hint()
