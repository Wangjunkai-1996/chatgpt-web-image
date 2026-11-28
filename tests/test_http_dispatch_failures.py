"""Partial submission and uncertain worker-exit handling, without real processes."""
from types import SimpleNamespace

import pytest

from cgimg import http_dispatch
from cgimg.http_api import ImageRequest
from cgimg.http_dispatch import Dispatcher


def test_partial_executor_submission_keeps_completed_image_and_releases_slots(monkeypatch):
    rows = [{"_cgimg_http_id": str(i), "user_id": f"user-{i}",
             "access_token": f"token-{i}"} for i in range(3)]
    calls = []

    def run(account_id, payload):
        calls.append(account_id)
        return [{"b64_json": account_id}]

    dispatcher = Dispatcher(max_concurrency=3, run_image=run, load_accounts=lambda: rows)
    original_submit = dispatcher._executor.submit
    submissions = []

    def submit(*args, **kwargs):
        submissions.append(args)
        if len(submissions) == 2:
            raise RuntimeError("simulated executor resource exhaustion")
        return original_submit(*args, **kwargs)

    monkeypatch.setattr(dispatcher._executor, "submit", submit)
    try:
        result = dispatcher.generate(ImageRequest(prompt="Draw a tree", n=3))
        assert result == [{"b64_json": "0"}]
        assert calls == ["0"]
        assert dispatcher.active_count == 0
        monkeypatch.setattr(dispatcher._executor, "submit", original_submit)
        assert len(dispatcher.generate(ImageRequest(prompt="Draw a tree", n=3))) == 3
        assert dispatcher.active_count == 0
    finally:
        dispatcher.close()


@pytest.mark.parametrize("outcome", ["timeout", "signal", "success", "error"])
def test_worker_lease_is_retained_only_for_uncertain_exit(monkeypatch, outcome):
    events = []
    monkeypatch.setenv("CGIMG_TASK_TIMEOUT", "20")

    def claim(account_id, seconds):
        events.append(("claim", account_id, seconds))
        return "lease-for-this-attempt"

    def release(account_id, lease):
        events.append(("release", account_id, lease))

    def cooldown(account_id, seconds):
        events.append(("cooldown", account_id, seconds))

    def run(command, **kwargs):
        events.append(("run", command[-1], kwargs["timeout"]))
        if outcome == "timeout":
            raise http_dispatch.subprocess.TimeoutExpired(command, kwargs["timeout"])
        code = {"signal": -9, "success": 0, "error": 1}[outcome]
        return SimpleNamespace(returncode=code, stdout='{"data":[{"b64_json":"aW1hZ2U="}]}')

    monkeypatch.setattr(http_dispatch, "claim_account", claim)
    monkeypatch.setattr(http_dispatch, "release_account", release)
    monkeypatch.setattr(http_dispatch, "cooldown_account", cooldown)
    monkeypatch.setattr(http_dispatch.subprocess, "run", run)
    request = ImageRequest(prompt="Draw a tree")
    if outcome == "success":
        assert http_dispatch.run_image("account-id", request) == [{"b64_json": "aW1hZ2U="}]
    else:
        with pytest.raises(RuntimeError):
            http_dispatch.run_image("account-id", request)
    assert events[:2] == [("claim", "account-id", 920), ("run", "account-id", 20)]
    if outcome in {"timeout", "signal"}:
        assert events[2:] == [("cooldown", "account-id", 900)]
    else:
        assert events[2:] == [("release", "account-id", "lease-for-this-attempt")]
