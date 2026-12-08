"""One preflight denial completes one client request even when two accounts are available."""
from contextlib import redirect_stdout
from io import StringIO
import sys
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from cgimg import http_accounts as store, http_dispatch, http_managed as managed, http_upstream as upstream, http_worker
from cgimg.http_api import create_app
from tests.test_http_managed import command
from tests.test_http_web_models import backend


@pytest.mark.parametrize("balance,public_code", [
    (0, "image_upstream_quota_exhausted"),
    (None, "image_generation_failed"),
])
def test_preflight_stops_one_request_before_submission(tmp_path, monkeypatch, backend, balance, public_code):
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

    def fixture_backend(_, work):
        _, row = managed.snapshot(work)
        backend._get_me = lambda: {"id": row["web_user_id"], "email": row["email"]}
        backend._get_default_account = lambda: {"account_id": row["workspace_id"], "plan_type": "free"}
        def quota():
            quota_checks.append(work.account_id)
            return {"limits_progress": [{"feature_name": "image_gen", "remaining": balance}]}
        backend._get_conversation_init = quota
        backend.session.request = lambda *a, **k: pytest.fail("unexpected generation or upload")
        return backend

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
            except managed.UpstreamIssue:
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
            response = client.post("/v1/images/generations", headers={"Authorization": "Bearer " + key},
                                   json={"prompt": "Synthetic test", "n": 1})
    finally:
        dispatcher.close()
    assert response.status_code == 502 and response.json()["error"]["code"] == public_code
    assert len(attempts) == 1 and attempts == quota_checks
    histories = [managed.query("quota-test", number)["row"]["recent_usage"] for number in (1, 2)]
    event, = [event for history in histories for event in history]
    assert event["charge"] == "unused" and event["stage"] == "quota"
    assert event["diagnostic"]["code"] == (public_code if balance == 0 else "quota_unknown")
