"""Synthetic coverage for private receipts and generation lease barriers."""
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from curl_cffi.requests import Session as CurlSession
from fastapi.testclient import TestClient

from cgimg import http_accounts as store, http_managed as managed, http_upstream as upstream
from cgimg.http_api import create_app
from cgimg.http_leases import LeaseBusy
from cgimg.http_management_api import Settings

DIGEST = b"d" * 32
FAKE_ACCESS = "synthetic-access"
FAKE_REFRESH = "synthetic-refresh"
PUT = "/internal/accounts/auth-test/7"
GET = "/internal/accounts?source_instance=auth-test&account_id=7"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path))


def command(revision=1, state="active", reason="enroll", permanent=False):
    body = dict(expected_target_instance="image-test", operation_id=str(uuid4()),
                managed_revision=revision, desired_state=state, reason=reason, permanent=permanent)
    if state == "active":
        body["credentials"] = {"access_token": FAKE_ACCESS, "refresh_token": FAKE_REFRESH,
                               "expected_email": " Sample@example.test "}
    return body


def receive(body):
    return managed.receive("auth-test", 7, body, DIGEST)


def receipt():
    return managed.query("auth-test", 7)["row"]


def ready():
    body = command()
    receive(body)
    work = managed.claim_maintenance()
    managed.complete_validation(work, upstream.Proof("web-user", "sample@example.test", "personal", 2, None))
    return body, work.account_id


def test_private_api_remains_readable_without_digest(tmp_path):
    digest = tmp_path / "digest-key"
    digest.write_bytes(DIGEST)
    app = create_app("p" * 32, management=Settings("m" * 32, "auth-test", "image-test", digest))
    client = TestClient(app)  # Host API only, without starting network maintenance.
    headers = {"authorization": "Bearer " + "m" * 32}
    wrong = client.put(PUT, headers={"authorization": "Bearer " + "p" * 32}, content="not JSON")
    assert wrong.status_code == 401
    assert wrong.headers["Cache-Control"] == "no-store"
    assert wrong.json() == {"code": "invalid_management_key"}
    body = command()
    accepted = client.put(PUT, headers=headers, json=body)
    assert accepted.status_code == 202
    assert accepted.json()["row"]["active_revision"] == 0
    replay = client.put(PUT, headers=headers, json=body)
    assert replay.status_code == 200
    assert replay.json() == accepted.json()
    assert FAKE_REFRESH not in replay.text
    invalid = client.put(PUT, headers={**headers, "content-type": "application/json"},
                         content=json.dumps(body)[:-1] + ', "managed_revision": 2}')
    assert invalid.status_code == 400
    digest.unlink()
    assert client.put(PUT, headers=headers, json=body).status_code == 503
    assert client.get(GET, headers=headers).json() == accepted.json()


def test_receipt_replay_does_not_roll_back_rotated_credentials():
    body, account_id = ready()
    work = managed.claim_generation(account_id, 90)
    managed.rotate(work, {"access_token": "new-access", "refresh_token": "new-refresh"})
    assert receive(body)[1]["credential_revision"] == 2
    assert managed.snapshot(work)[0]["refresh_token"] == "new-refresh"
    assert managed.can_finish(work)
    managed.release(work)
    assert managed.claim_generation(account_id, 90)


def test_terminal_from_old_active_drain_requires_trusted_personal_endpoint():
    _, account_id = ready()
    work = managed.claim_generation(account_id, 90)
    replacement = command(2, reason="reauthorize")
    assert receive(replacement)[1]["state"] == "draining"
    first = upstream.classify(401, {}, "generate", "web_generation")
    managed.record_issue(work, first)
    assert receipt()["state"] == "draining"
    assert receipt()["observation"]["managed_revision"] == 1
    evidence = {"error": {"code": "account_deleted"}}
    unscoped = upstream.classify(401, evidence, "poll", "web_poll")
    managed.record_issue(work, unscoped)
    assert receipt()["terminal_blocked"] is False
    personal = upstream.classify(401, evidence, "identity", "web_me")
    managed.record_issue(work, personal)
    row = receipt()
    assert (row["state"], row["terminal_blocked"], row["permanent"]) == ("removed", True, False)
    assert (row["accepted_revision"], row["operation_id"]) == (2, replacement["operation_id"])
    assert (row["active_revision"], row["credential_revision"]) == (1, 1)
    assert row["observation"]["kind"] == "official_terminal"
    assert FAKE_ACCESS not in store._path().read_text()
    with pytest.raises(managed.ProtocolError, match="terminal_binding"):
        receive(command(3, reason="resume"))
    assert receive(command(3, "removed", "official_terminal", True))[1]["active_revision"] == 3


class Session:
    def __init__(self, status):
        self.headers = {"Authorization": "Bearer " + FAKE_ACCESS}
        self.calls = []
        self.status = status

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return SimpleNamespace(status_code=self.status, text="{}", headers={})


def backend(status, stream=lambda *_: iter(())):
    return SimpleNamespace(session=Session(status), access_token=FAKE_ACCESS,
                           _stream_picture_conversation=stream)


def test_typed_401_only_for_authenticated_first_party():
    _, account_id = ready()
    work = managed.claim_generation(account_id, 90)
    client = upstream.install_hooks(backend(401), work)
    client.session.request("GET", "https://files.example.test/signed")
    assert client.session.calls[-1][2]["headers"]["Authorization"] == ""
    assert receipt()["observation"] is None
    with pytest.raises(managed.UpstreamIssue):
        client.session.request("GET", "https://chatgpt.com/backend-api/me")
    assert receipt()["state"] == "reauth_required"
    issue = receipt()["observation"]
    assert (issue["source_endpoint"], issue["managed_revision"], issue["credential_revision"]) == ("web_me", 1, 1)


def test_submission_attempt_is_persisted_and_unique_per_lease():
    _, account_id = ready()
    work = managed.claim_generation(account_id, 90)
    client = upstream.install_hooks(backend(200), work)
    path = "https://chatgpt.com/backend-api/f/conversation"
    client.session.request("POST", path)
    with pytest.raises(LeaseBusy):
        client.session.request("POST", path)
    assert len(client.session.calls) == 1
    assert store._read_all()[0][managed.L]["possibly_submitted"]


def test_missing_quota_is_distinct_from_verified_zero():
    me = {"id": "user", "email": "person@example.test"}
    personal = {"account_structure": "personal", "account_id": "workspace", "plan_type": "free"}
    with pytest.raises(managed.UpstreamIssue) as issue:
        upstream.parse_proof(me, personal, {"limits_progress": []})
    assert issue.value.code == "quota_unknown"
    assert upstream.parse_proof(me, personal, {"limits_progress": [
        {"feature_name": "image_gen", "remaining": 0},
    ]}).remaining == 0


def test_free_default_account_allows_omitted_structure():
    me = {"id": "user", "email": "person@example.test"}
    free = {"account_id": "workspace", "plan_type": "free", "is_deactivated": False}
    quota = {"limits_progress": [{"feature_name": "image_gen", "remaining": 3}]}
    assert upstream.parse_proof(me, free, quota) == upstream.Proof(
        "user", "person@example.test", "workspace", 3, None,
    )

    for conflict in ({"account_structure": "workspace"}, {"account_id": ""}, {"plan_type": "team"}):
        with pytest.raises(managed.UpstreamIssue) as issue:
            upstream.parse_proof(me, free | conflict, quota)
        assert issue.value.code == "plan_conflict"

    with pytest.raises(managed.UpstreamIssue) as issue:
        upstream.parse_proof(me, free | {"is_deactivated": True}, quota)
    assert issue.value.code == "deactivated_workspace"


@pytest.mark.parametrize(("verb", "path", "endpoint"), [
    ("get", "/backend-api/me", "web_me"),
    ("post", "/backend-api/f/conversation/prepare", "web_generation"),
    ("post", "/backend-api/sentinel/chat-requirements/prepare", "web_generation"),
    ("post", "/backend-api/sentinel/chat-requirements/finalize", "web_generation"),
])
def test_curl_verbs_intercept_pre_submission_auth(verb, path, endpoint):
    _, account_id = ready()
    work = managed.claim_generation(account_id, 90)
    transport = Session(401)
    with CurlSession(headers=transport.headers) as session:
        session.request = transport.request
        client = backend(401)
        client.session = session
        upstream.install_hooks(client, work)
        with pytest.raises(managed.UpstreamIssue, match="upstream_401"):
            getattr(session, verb)("https://chatgpt.com" + path)
    assert len(transport.calls) == 1 and transport.calls[0][0] == verb.upper()
    assert receipt()["observation"]["source_endpoint"] == endpoint
    assert receipt()["state"] == "reauth_required"
    assert not managed.may_have_submitted(work)
