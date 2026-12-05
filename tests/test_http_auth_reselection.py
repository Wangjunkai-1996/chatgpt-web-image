"""Auth reselection through the real store, transport hooks, dispatcher and HTTP API."""
import json
import time
from threading import Lock
from types import SimpleNamespace
from uuid import uuid4

import pytest

from cgimg import http_accounts as store, http_dispatch, http_managed as managed
from cgimg import http_upstream as upstream
from cgimg.http_capacity import PreSubmissionRejection
from tests.test_http_api import HEADERS, IMAGE, api, post
from tests.test_http_edits import post as edit

UPLOAD = "https://chatgpt.com/backend-api/files"
GENERATE = "https://chatgpt.com/backend-api/f/conversation"


@pytest.fixture
def scenario(tmp_path, monkeypatch, request, api):
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path))
    app, client = api

    def make(modes, *, alias=False, token_code="token_revoked"):
        identifiers = []
        for number in range(len(modes)):
            email = f"fixture-{number}@example.test"
            command = {
                "expected_target_instance": "image-test", "operation_id": str(uuid4()),
                "managed_revision": 1, "desired_state": "active", "reason": "enroll", "permanent": False,
                "credentials": {"expected_email": email, "access_token": f"fixture-access-{number}",
                                "refresh_token": f"fixture-refresh-{number}"},
            }
            managed.receive("auth-test", number + 1, command, b"d" * 32)
            work = managed.claim_maintenance()
            managed.complete_validation(work, upstream.Proof(
                f"user-{number}", email, f"workspace-{number}", 3,
                managed.timestamp(time.time() + 3600), 3))
            identifiers.append(work.account_id)

        worker_calls, network_calls, child_failures = [], [], []
        lock = Lock()

        class Worker:
            def __init__(self, argv, **_kwargs):
                self.work = managed.open_work(argv[3], argv[4])
                self.work.diagnostic_fd = _kwargs["pass_fds"][0]
                self.work.diagnostic_child = True
                self.number = identifiers.index(self.work.account_id)
                self.returncode = None
                with lock:
                    worker_calls.append(self.number)

            def communicate(self, encoded, **_kwargs):
                payload = json.loads(encoded)
                assert payload["n"] == 1
                mode = modes[self.number]
                row, _ = managed.snapshot(self.work)

                def send(method, url, **_options):
                    with lock:
                        network_calls.append((self.number, method, url))
                    if mode == "unknown" and url == GENERATE:
                        raise TimeoutError("synthetic ambiguous submission")
                    rejected = (mode == "auth" and url == UPLOAD or
                                mode == "submitted_auth" and url == GENERATE)
                    body = {"error": {"code": token_code}} if token_code else {}
                    return SimpleNamespace(status_code=401 if rejected else 200,
                                           text=json.dumps(body if rejected else {}), headers={})

                backend = SimpleNamespace(access_token=row["access_token"],
                    session=SimpleNamespace(headers={"Authorization": "Bearer " + row["access_token"]},
                                            request=send),
                    _stream_picture_conversation=lambda *_a, **_kw: iter(()))
                upstream.install_hooks(backend, self.work)
                try:
                    if mode == "quota":
                        with store._locked():
                            rows = store._read_all()
                            _, selected = store._find(rows, self.work.account_id)
                            selected[managed.M]["quota_remaining"] = 0
                            store._save_all(rows)
                    backend.session.request("POST", UPLOAD)
                    backend.session.request("POST", GENERATE)
                    managed.generated(self.work)
                except (managed.UpstreamIssue, TimeoutError, PreSubmissionRejection) as exc:
                    with lock:
                        child_failures.append((self.number, type(exc).__name__))
                    self.returncode = 1
                    # Auth failure has no trusted stdout sentinel; the parent
                    # must derive safe reselection from the durable receipt.
                    output = exc.reason if isinstance(exc, PreSubmissionRejection) else ""
                    return output, ""
                self.returncode = 0
                return json.dumps({"data": [IMAGE]}), ""

            def terminate(self):
                self.returncode = -15

            def poll(self):
                return self.returncode

        monkeypatch.setattr(http_dispatch.subprocess, "Popen", Worker)
        load = None
        if alias:
            def load():
                pool = store.load_dispatch_pool()
                first = next(row for row in pool.rows if row[store.ID_FIELD] == identifiers[0])
                duplicate = dict(first, **{store.ID_FIELD: "same-account-alias"})
                # A stale sibling listing must not let the rejected identity
                # re-enter the request even if it still appears ready.
                duplicate[managed.M] = dict(first[managed.M], state="ready")
                return [pool.candidates[0], duplicate, *pool.candidates[1:]] if first in pool.candidates else [duplicate, *pool.candidates]

        dispatcher = http_dispatch.Dispatcher(max_concurrency=3, load_accounts=load)
        request.addfinalizer(dispatcher.close)
        app.state.generate = dispatcher.generate

        def receipt(number):
            return managed.query("auth-test", number + 1)["row"]

        return SimpleNamespace(client=client, dispatcher=dispatcher, workers=worker_calls,
            network=network_calls, failures=child_failures, receipt=receipt, identifiers=identifiers)

    return make


def generation_posts(run):
    return [number for number, method, url in run.network if method == "POST" and url == GENERATE]


def assert_auth_unused(run, number):
    row = run.receipt(number)
    assert row["state"] == "reauth_required" and not row["terminal_blocked"]
    event, = row["recent_usage"]
    assert (event["outcome"], event["charge"], event["http_status"]) == ("failure", "unused", 401)
    assert row["quota_remaining"] == 3 and row["successful_images_total"] == 0
    assert event["diagnostic"]["stage"] == "upload"
    with pytest.raises(RuntimeError, match="unavailable"):
        managed.claim_generation(run.identifiers[number], 30)


def assert_auth_error(response):
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "image_auth_unavailable"
    assert "Retry-After" not in response.headers
    assert "fixture-" not in response.text


@pytest.mark.parametrize("token_code", ["token_revoked", None])
def test_upload_401_reselects_other_identity_without_duplicate_submission(scenario, token_code):
    run = scenario(["auth", "success"], alias=True, token_code=token_code)
    response = edit(run.client, headers=HEADERS)
    assert response.status_code == 200 and response.json()["data"] == [IMAGE]
    assert run.workers == [0, 1] and generation_posts(run) == [1]
    assert_auth_unused(run, 0)
    second = run.receipt(1)
    assert second["successful_images_total"] == 1 and second["quota_remaining"] == 2
    event, = second["recent_usage"]
    assert (event["outcome"], event["charge"]) == ("success", "used")
    assert run.dispatcher.active_count == 0


@pytest.mark.parametrize("editing", [False, True])
@pytest.mark.parametrize("modes,expected", [(["auth"], [0]),
                                           (["auth"] * 4 + ["success"], [0, 1, 2, 3])])
def test_no_backup_or_three_failed_replacements_never_starts_a_fourth(scenario, editing, modes, expected):
    run = scenario(modes)
    response = edit(run.client, headers=HEADERS) if editing else post(run.client)
    assert_auth_error(response)
    assert run.workers == expected and generation_posts(run) == []
    for number in expected:
        assert_auth_unused(run, number)
    for number in range(len(expected), len(modes)):
        assert run.receipt(number)["recent_usage"] == []
    assert run.dispatcher.active_count == 0


@pytest.mark.parametrize("editing", [False, True])
def test_third_replacement_can_succeed_without_repeating_generation(scenario, editing):
    run = scenario(["auth", "auth", "auth", "success"], alias=True)
    response = edit(run.client, headers=HEADERS) if editing else post(run.client)
    assert response.status_code == 200 and response.json()["data"] == [IMAGE]
    assert run.workers == [0, 1, 2, 3] and generation_posts(run) == [3]
    for number in range(3):
        assert_auth_unused(run, number)
    row = run.receipt(3)
    event, = row["recent_usage"]
    assert (event["outcome"], event["charge"]) == ("success", "used")
    assert row["successful_images_total"] == 1 and row["quota_remaining"] == 2
    assert run.dispatcher.active_count == 0


@pytest.mark.parametrize("modes", [["auth", "quota", "auth", "quota", "success"],
                                   ["quota", "auth", "quota", "auth", "success"]])
def test_auth_and_quota_rejections_share_three_replacement_rounds(scenario, modes):
    run = scenario(modes)
    assert_auth_error(edit(run.client, headers=HEADERS))
    assert run.workers == [0, 1, 2, 3] and generation_posts(run) == []
    for number, mode in enumerate(modes[:4]):
        if mode == "auth":
            assert_auth_unused(run, number)
        else:
            event, = run.receipt(number)["recent_usage"]
            assert (event["outcome"], event["charge"]) == ("failure", "unused")
            assert run.receipt(number)["successful_images_total"] == 0
    assert run.receipt(4)["recent_usage"] == []
    assert run.dispatcher.active_count == 0


def test_submitted_401_never_reselects_or_repeats_generation(scenario):
    run = scenario(["submitted_auth", "success"])
    response = edit(run.client, headers=HEADERS)
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "image_generation_failed"
    assert run.workers == [0] and generation_posts(run) == [0]
    event, = run.receipt(0)["recent_usage"]
    assert (event["outcome"], event["charge"], event["http_status"]) == ("failure", "unknown", 401)
    assert run.receipt(1)["recent_usage"] == []
    assert run.dispatcher.active_count == 0


def test_successful_image_survives_failed_auth_reselection(scenario):
    run = scenario(["success", "auth", "auth", "auth", "auth", "success"])
    response = edit(run.client, fields={"n": 2}, headers=HEADERS)
    assert response.status_code == 200 and response.json()["data"] == [IMAGE]
    assert sorted(run.workers) == [0, 1, 2, 3, 4] and generation_posts(run) == [0]
    assert run.receipt(0)["successful_images_total"] == 1
    for number in range(1, 5):
        assert_auth_unused(run, number)
    assert run.receipt(5)["recent_usage"] == []
    assert run.dispatcher.active_count == 0


def test_auth_rejection_mixed_with_unknown_submission_does_not_retry(scenario):
    run = scenario(["auth", "unknown", "success"])
    response = edit(run.client, fields={"n": 2}, headers=HEADERS)
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "image_generation_failed"
    assert sorted(run.workers) == [0, 1] and generation_posts(run) == [1]
    assert_auth_unused(run, 0)
    assert run.receipt(1)["recent_usage"][0]["charge"] == "unknown"
    assert run.receipt(2)["recent_usage"] == []
    assert run.dispatcher.active_count == 0
