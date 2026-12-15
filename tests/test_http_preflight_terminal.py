"""One client request can replace an account rejected during its last-image check."""
import base64
from contextlib import redirect_stdout
from io import StringIO
import sys
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from cgimg import http_accounts as store, http_dispatch, http_managed as managed, http_upstream as upstream, http_worker
from cgimg.http_api import create_app
from cgimg.http_capacity import PreSubmissionRejection
from tests.test_http_managed import command
from tests.test_http_web_models import Response, SUBMIT, backend, image_result


@pytest.mark.parametrize("balance,fallback,status,public_code", [
    (0, False, 502, "image_upstream_quota_exhausted"),
    (None, False, 200, None),
    (0, True, 200, None),
])
def test_preflight_reselection(tmp_path, monkeypatch, backend, balance, fallback, status, public_code):
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path))
    for number in (1, 2):
        payload = command()
        email = f"image{number}@example.test"
        payload["credentials"] = {"access_token": f"token-{number}", "refresh_token": f"refresh-{number}",
                                  "expected_email": email}
        managed.receive("quota-test", number, payload, b"d" * 32)
        work = managed.claim_maintenance()
        managed.complete_validation(work, upstream.Proof(f"user-{number}", email, f"workspace-{number}", 1, None))
    attempts = []
    quota_checks = []
    submissions = []
    encoded = image_result().data[0]["b64_json"]
    original_stream = backend._stream_picture_conversation

    def fixture_backend(_, work):
        _, row = managed.snapshot(work)
        backend._get_me = lambda: {"id": row["web_user_id"], "email": row["email"]}
        backend._get_default_account = lambda: {"account_id": row["workspace_id"], "plan_type": "free"}
        def quota():
            quota_checks.append(work.account_id)
            remaining = 2 if fallback and row["web_user_id"] == "user-2" else balance
            return {"limits_progress": [{"feature_name": "image_gen", "remaining": remaining}]}
        backend._get_conversation_init = quota
        backend._stream_picture_conversation = original_stream
        def request(method, url, **kwargs):
            expected_user = "user-2" if fallback else "user-1"
            assert row["web_user_id"] == expected_user
            response = Response()
            if url.endswith(SUBMIT):
                assert method == "POST"
                submissions.append(work.account_id)
                response.iter_lines = lambda: iter([b'data: {"conversation_id":"synthetic"}', b"data: [DONE]"])
            return response
        backend.session.request = request
        backend.resolve_conversation_image_urls = lambda *a, **kw: ["https://example.test/fixture.png"]
        backend.download_image_bytes = lambda *_: [base64.b64decode(encoded)]
        return upstream.install_hooks(backend, work)

    monkeypatch.setattr(upstream, "_new_backend", fixture_backend)

    class Worker:
        def __init__(self, argv, **kwargs):
            self.work = managed.open_work(argv[3], argv[4])
            self.work.diagnostic_fd = kwargs["pass_fds"][0]
            self.work.diagnostic_child = True
            self.returncode = None
            attempts.append(self.work.account_id)

        def communicate(self, encoded, **kwargs):
            out = StringIO()
            try:
                with patch.object(sys, "stdin", StringIO(encoded)), redirect_stdout(out):
                    http_worker._generate(self.work)
            except PreSubmissionRejection as exc:
                print(exc.reason, file=out)
                self.returncode = 1
            else:
                self.returncode = 0
            return out.getvalue(), ""

    monkeypatch.setattr(http_dispatch.subprocess, "Popen", Worker)
    key = "test-preflight-terminal-only"
    app = create_app(key, max_concurrency=2)
    dispatcher = http_dispatch.Dispatcher(2)
    app.state.generate = dispatcher.generate
    try:
        assert len(store.load_dispatch_accounts()) == 2
        with TestClient(app) as client:
            response = client.post("/v2/images/generations", headers={"Authorization": "Bearer " + key},
                                   json={"prompt": "Synthetic test", "n": 1})
    finally:
        dispatcher.close()
    assert response.status_code == status
    if fallback:
        assert response.json()["data"][0]["b64_json"] == encoded
    elif balance is None:
        assert response.json()["data"][0]["b64_json"] == encoded
    else:
        assert response.json()["error"]["code"] == public_code
    expected_attempts = 2 if fallback or balance == 0 else 1
    assert len(attempts) == expected_attempts and attempts == quota_checks
    assert submissions == (attempts[1:] if fallback else attempts if balance is None else [])
    histories = [managed.query("quota-test", number)["row"]["recent_usage"] for number in (1, 2)]
    if balance is None:
        event, = histories[0]
        assert event["charge"] == "used" and histories[1] == []
    else:
        assert [history[0]["charge"] for history in histories] == (
            ["unused", "used"] if fallback else ["unused", "unused"])
        event, = histories[0]
    if balance == 0:
        assert event["stage"] == "quota"
        assert event["diagnostic"]["code"] == "quota_exhausted"
    elif balance is None:
        assert event["charge"] == "used" and "diagnostic" not in event
