"""Partial submission and uncertain worker-exit handling, without real processes."""
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cgimg import http_dispatch
from cgimg.http_accounts import StoreUnavailable
from cgimg.http_api import ImageRequest
from cgimg.http_dispatch import Dispatcher
from cgimg.super_resolution import SuperResolutionError
from tests.test_http_api import HEADERS, IMAGE, api, post
from tests.test_http_dispatch import accounts
from tests.test_http_edits import post as edit


@pytest.mark.parametrize("results, expected", [
    ([SuperResolutionError("upscale failed"), [{"b64_json": "second"}]], "second"),
    ([[{"b64_json": "first"}], SuperResolutionError("upscale failed")], "first"),
    ([RuntimeError("worker failed"), SuperResolutionError("upscale failed")], SuperResolutionError),
])
def test_batch_settles_started_workers_before_return(monkeypatch, results, expected):
    completed = []
    dispatcher = Dispatcher(max_concurrency=2, load_accounts=lambda: accounts(2))

    def run(account_id, payload):
        assert payload.allow_ai_upscale and payload.n == 1
        value = results[int(account_id)]
        completed.append(account_id)
        if isinstance(value, Exception):
            raise value
        return value

    def submit(function, *args):
        future = Future()
        future.run_test_worker = lambda: function(*args)
        return future

    def ordered(futures):
        for future in futures:
            try:
                future.set_result(future.run_test_worker())
            except Exception as exc:
                future.set_exception(exc)
            yield future

    dispatcher._run = run
    monkeypatch.setattr(dispatcher._executor, "submit", submit)
    monkeypatch.setattr(http_dispatch, "as_completed", ordered)
    request = ImageRequest(prompt="Draw a tree", size="3840x2160", n=2)
    try:
        if expected is SuperResolutionError:
            with pytest.raises(SuperResolutionError, match="upscale failed"):
                dispatcher.generate(request)
        else:
            assert dispatcher.generate(request) == [{"b64_json": expected}]
        assert completed == ["0", "1"]
        assert dispatcher.active_count == 0
    finally:
        dispatcher.close()


def test_partial_executor_submission_keeps_completed_image_and_releases_slots(monkeypatch):
    rows = accounts(3)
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


@pytest.mark.parametrize("editing", [False, True])
@pytest.mark.parametrize("completed,failure", [
    (0, StoreUnavailable()), (1, StoreUnavailable()),
    (1, [accounts(2)[1], {"_cgimg_http_id": "bad", "access_token": "bad-token", "restore_at": 10**400}]),
])
def test_reservation_failure_preserves_completed_images(api, request, editing, completed, failure):
    app, client = api
    load = Mock(side_effect=[accounts(1)] * completed + [failure])
    run = Mock(return_value=[IMAGE])
    dispatcher = Dispatcher(run_image=run, load_accounts=load)
    request.addfinalizer(dispatcher.close)
    app.state.generate = dispatcher.generate
    response = edit(client, fields={"n": 3}, headers=HEADERS) if editing else post(client, n=3)
    if completed:
        assert response.status_code == 200 and response.json()["data"] == [IMAGE]
    else:
        assert response.status_code == 502 and response.json()["error"]["code"] == "image_generation_failed"
    assert run.call_count == completed and load.call_count == 1 + completed
    assert dispatcher.active_count == 0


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


@pytest.mark.parametrize("mode,expected,exit_code,captured", [
    ("spawn", "worker_start_failed", None, FileNotFoundError),
    ("timeout", "worker_timeout", -9, http_dispatch.subprocess.TimeoutExpired),
    ("signal", "worker_interrupted", -15, None),
    ("child", "worker_failed", 1, None),
    ("bad_json", "worker_protocol_error", 0, ValueError),
    ("bad_shape", "worker_protocol_error", 0, ValueError),
    ("empty", "no_image", 0, RuntimeError),
])
def test_managed_dispatch_keeps_exit_evidence_and_captures_parent_errors(
        monkeypatch, mode, expected, exit_code, captured):
    work = SimpleNamespace(purpose="generate", account_id="test", lease_id="lease")
    errors, settlements = [], []

    class Worker:
        def __init__(self, *args, **kwargs):
            assert kwargs["stderr"] == http_dispatch.subprocess.DEVNULL
            if mode == "spawn":
                raise FileNotFoundError("worker")
            self.returncode = None

        def communicate(self, *_args, timeout=None):
            if mode == "timeout" and timeout is not None:
                raise http_dispatch.subprocess.TimeoutExpired("worker", timeout)
            self.returncode = exit_code
            return {"bad_shape": '{"data":{}}', "empty": '{"data":[]}'}.get(mode, "invalid"), ""

        def kill(self):
            self.returncode = -9

    monkeypatch.setattr(http_dispatch.subprocess, "Popen", Worker)
    monkeypatch.setattr(http_dispatch.http_managed, "can_finish", lambda _: True)
    monkeypatch.setattr(http_dispatch.http_managed, "may_have_submitted", lambda _: False)
    monkeypatch.setattr(http_dispatch.http_managed, "release", lambda _: None)
    monkeypatch.setattr(http_dispatch.diag, "capture", lambda _, exc, *, code: errors.append((code, exc)))
    monkeypatch.setattr(http_dispatch.http_managed_usage, "finish",
                        lambda _, code, *, exit_code: settlements.append((code, exit_code)))
    with pytest.raises((RuntimeError, ValueError, FileNotFoundError)):
        http_dispatch.run_managed(work)
    assert settlements == [(expected, exit_code)]
    if captured is None:
        assert not errors
    else:
        (code, exc), = errors
        assert code == expected and isinstance(exc, captured)
