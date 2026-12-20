"""Synthetic coverage for private receipts and generation lease barriers."""
import json
import re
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


def without_as_of(body):
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z", body["as_of"])
    return {key: value for key, value in body.items() if key != "as_of"}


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
    assert without_as_of(replay.json()) == without_as_of(accepted.json())
    assert FAKE_REFRESH not in replay.text
    invalid = client.put(PUT, headers={**headers, "content-type": "application/json"},
                         content=json.dumps(body)[:-1] + ', "managed_revision": 2}')
    assert invalid.status_code == 400
    digest.unlink()
    assert client.put(PUT, headers=headers, json=body).status_code == 503
    assert without_as_of(client.get(GET, headers=headers).json()) == without_as_of(accepted.json())


def test_private_receipt_queries_use_read_only_snapshot(tmp_path):
    _, first = receive(command())
    _, second = managed.receive("auth-test", 8, command(state="paused", reason="pause"), DIGEST)
    account_file = tmp_path / "auth.json"
    account_file.with_suffix(".lock").unlink()
    content = account_file.read_bytes()
    app = create_app("p" * 32, management=Settings("m" * 32, "auth-test", "image-test", None))
    client = TestClient(app)
    headers = {"authorization": "Bearer " + "m" * 32}
    page = "/internal/accounts?source_instance=auth-test&limit=1&after_account_id="
    tmp_path.chmod(0o500)
    try:
        point = client.get(GET, headers=headers)
        first_page = client.get(page + "0", headers=headers)
        last_page = client.get(page + "7", headers=headers)
    finally:
        tmp_path.chmod(0o700)

    for response in (point, first_page, last_page):
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
    point_body, first_body, last_body = (without_as_of(response.json()) for response in (point, first_page, last_page))
    inventory_revision = point_body.pop("inventory_revision")
    assert re.fullmatch(r"[0-9a-f]{32}:[1-9][0-9]*", inventory_revision)
    assert first_body.pop("inventory_revision") == last_body.pop("inventory_revision") == inventory_revision
    assert point_body == {"target_instance": "image-test", "row": first}
    revision = first_body.pop("snapshot_revision")
    assert revision == last_body.pop("snapshot_revision")
    assert re.fullmatch("[0-9a-f]{64}", revision)
    assert first_body == {"target_instance": "image-test", "rows": [first], "next_after_account_id": 7}
    assert last_body == {"target_instance": "image-test", "rows": [second], "next_after_account_id": None}
    assert account_file.read_bytes() == content
    assert list(tmp_path.iterdir()) == [account_file]


def test_missing_recheck_deadline_does_not_change_list_revision(monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr(managed.time, "time", lambda: now)
    ready()
    rows = store._read_all()
    rows[0][managed.M].update(state="quota_wait", quota_remaining=None, next_check_at=None)
    store._save_all(rows)
    first = managed.query("auth-test")
    now += 1
    assert without_as_of(managed.query("auth-test")) == without_as_of(first)
    assert "quota_recheck_not_before" not in first["rows"][0]
    assert first["rows"][0]["dispatch_block_reason"] == "quota_unknown"

    scheduled = managed.timestamp(now + 60)
    rows[0][managed.M]["next_check_at"] = scheduled
    store._save_all(rows)
    changed = managed.query("auth-test")
    assert changed["rows"][0]["quota_recheck_not_before"] == scheduled
    assert changed["snapshot_revision"] != first["snapshot_revision"]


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


@pytest.mark.parametrize("response,expected", [
    (404, "upstream_http_error"), (ConnectionResetError(), "upstream_connection_error"),
    (TimeoutError(), "upstream_timeout"), (RuntimeError(), "upstream_transport_error"),
])
def test_failed_upload_preserves_cause_and_compatible_observation(monkeypatch, response, expected):
    from cgimg import http_diagnostics as diag

    _, identifier = ready()
    work = managed.claim_generation(identifier, 90)
    client = backend(response)
    stages, reports = [], []
    monkeypatch.setattr(diag, "enter", lambda _, stage: stages.append(stage))
    monkeypatch.setattr(diag, "capture", lambda _, exc, **fields: reports.append((exc, fields)))
    if isinstance(response, Exception):
        def fail(*args, **kwargs):
            raise response
        client.session.request = fail
    upstream.install_hooks(client, work)
    with pytest.raises(Exception):
        client.session.request("POST", "https://chatgpt.com/backend-api/files")
    assert stages == ["upload"]
    assert reports[0][1] == {"code": expected, "status": 404 if response == 404 else None}
    if isinstance(response, Exception):
        assert reports[0][0] is response
    row = receipt()
    assert row["state"] == "quota_wait"
    assert (row["observation"]["code"] if row["observation"] else None) == (
        "upstream_timeout" if expected == "upstream_timeout" else None)


def test_optional_cleanup_after_generation_cannot_replace_the_image_failure():
    from cgimg import http_diagnostics as diag, http_managed_usage as usage
    _, identifier = ready()
    work = managed.claim_generation(identifier, 90)
    diag.enter(work, "stream")
    diag.capture(work, RuntimeError("fixture"), code="upstream_stream_error")
    client = upstream.install_hooks(backend(401), work)
    with pytest.raises(managed.UpstreamIssue):
        client.session.request("PATCH", "https://chatgpt.com/backend-api/conversation/fixture")
    usage.finish(work, "worker_failed")
    row = receipt()
    assert row["state"] == "reauth_required"
    assert row["observation"]["code"] == "upstream_401"
    fault = row["recent_usage"][-1]["diagnostic"]
    assert (fault["stage"], fault["code"]) == ("stream", "upstream_stream_error")


@pytest.mark.parametrize("response,code", [(404, "upstream_403"), (ConnectionError(), "upstream_timeout")])
def test_validation_keeps_existing_observation_contract(response, code):
    receive(command())
    work = managed.claim_maintenance()
    client = backend(response)
    if isinstance(response, Exception):
        def fail(*args, **kwargs):
            raise response
        client.session.request = fail
    upstream.install_hooks(client, work)
    with pytest.raises(Exception):
        client.session.request("GET", "https://chatgpt.com/backend-api/me")
    row = receipt()
    assert row["observation"]["code"] == code
    assert row["state"] == "pending_validation" and row["next_check_at"] > row["checked_at"]


@pytest.mark.parametrize("failure,expected_stage,expected_code", [
    ("stream_timeout", "stream", "upstream_timeout"), ("poll_timeout", "poll", "upstream_timeout"),
    ("signed_download", "download", "upstream_http_error"), ("unknown", "stream", "worker_failed"),
])
def test_generation_fault_survives_optional_probe(monkeypatch, failure, expected_stage, expected_code):
    from services.openai_backend_api import ImagePollTimeoutError, ImageStreamHardTimeoutError
    from services.protocol import conversation
    from utils.helper import UpstreamHTTPError
    _, identifier = ready()
    work = managed.claim_generation(identifier, 90)
    client = backend(200)
    client._poll_image_results = lambda *_args, **_kwargs: ([], [])
    client.close = lambda: None
    monkeypatch.setattr(upstream, "_new_backend", lambda *_: client)

    def outputs(api, request):
        api.progress_callback("generating")
        try:
            raise ConnectionError("ignored optional probe")
        except ConnectionError:
            pass
        if failure == "signed_download":
            request.progress_callback("receiving_image")
            raise UpstreamHTTPError("image_download", 404, "private untrusted body")
        if failure == "poll_timeout":
            raise ImagePollTimeoutError()
        if failure == "stream_timeout":
            raise ImageStreamHardTimeoutError()
        raise LookupError("private untrusted body")

    monkeypatch.setattr(conversation, "stream_image_outputs", outputs)
    with pytest.raises((RuntimeError, LookupError)):
        list(upstream.outputs(work, conversation.ConversationRequest()))
    fault = work.diagnostic_fault
    assert (fault["stage"], fault["code"]) == (expected_stage, expected_code)
    assert fault.get("http_status") == (404 if failure == "signed_download" else None)
    assert fault["frames"][-1][1] == "outputs"
    assert "private" not in json.dumps(fault)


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
    assert upstream.parse_proof(me, personal, {"limits_progress": []}) == upstream.Proof(
        "user", "person@example.test", "workspace", None, None,
    )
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

    with pytest.raises(managed.UpstreamIssue) as issue:
        upstream.parse_proof(me, free | {"account_id": ""}, quota)
    assert issue.value.code == "plan_conflict"

    with pytest.raises(managed.UpstreamIssue) as issue:
        upstream.parse_proof(me, free | {"is_deactivated": True}, quota)
    assert issue.value.code == "deactivated_workspace"


@pytest.mark.parametrize("plan,structure", [("plus", None), ("pro", "personal"), ("team", "workspace"), (None, "workspace")])
@pytest.mark.parametrize("remaining", [0, 3, None])
def test_validation_uses_image_capability_and_preserves_plan_metadata(plan, structure, remaining):
    me = {"id": "web-user", "email": "sample@example.test"}
    account = {"account_id": "workspace", "plan_type": plan, "account_structure": structure}
    with pytest.raises(managed.UpstreamIssue) as issue:
        upstream.parse_proof(me, account, {"limits_progress": []})
    assert issue.value.code == "quota_unknown"
    quota = {"limits_progress": [{"feature_name": "image_gen", "remaining": remaining}]}
    proof = upstream.parse_proof(me, account, quota)
    assert proof.plan_type == plan and proof.remaining == remaining
    receive(command())
    work = managed.claim_maintenance()
    managed.complete_validation(work, proof)
    row = receipt()
    assert row["plan_type"] == proof.plan_type and row["quota_remaining"] == remaining
    if remaining == 0:
        assert row["state"] == "quota_wait"
        with pytest.raises(LeaseBusy):
            managed.claim_generation(work.account_id, 90)
    else:
        assert row["state"] == "ready"
        if remaining is None:
            assert row["quota_mode"] == "unreported"
            persisted = store._read_all()[0][managed.M]
            assert persisted.get("image_quota_unreported") is True
            assert "quota_mode" not in persisted
        assert managed.claim_generation(work.account_id, 90)


def test_workspace_terminal_observation_does_not_retire_entire_account():
    me = {"id": "web-user", "email": "sample@example.test"}
    account = {"account_id": "workspace", "plan_type": "free", "account_structure": "workspace"}
    quota = {"limits_progress": [{"feature_name": "image_gen", "remaining": 3}]}
    receive(command())
    work = managed.claim_maintenance()
    managed.complete_validation(work, upstream.parse_proof(me, account, quota))
    active = managed.claim_generation(work.account_id, 90)
    issue = upstream.classify(401, {"error": {"code": "account_deleted"}}, "identity", "web_me")
    managed.record_issue(active, issue)
    row = receipt()
    assert row["state"] == "review_required" and row["terminal_blocked"] is False
    assert row["observation"]["kind"] == "workspace_issue"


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
