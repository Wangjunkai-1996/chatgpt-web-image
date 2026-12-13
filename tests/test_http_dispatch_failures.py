"""Partial submission and uncertain worker-exit handling, without real processes."""
from concurrent.futures import Future
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cgimg import http_dispatch
from cgimg.http_accounts import StoreUnavailable
from cgimg.http_api import ImageRequest
from cgimg.http_capacity import CapacityError, NoAccountsConfigured, PreSubmissionRejection
from cgimg.http_dispatch import Dispatcher
from cgimg.http_leases import LeaseBusy
from cgimg.super_resolution import SuperResolutionError
from tests.test_http_api import HEADERS, IMAGE, api, post
from tests.test_http_dispatch import accounts
from tests.test_http_edits import post as edit


@pytest.mark.parametrize("results, expected", [
    ([SuperResolutionError("upscale failed"), [{"b64_json": "second"}]], "second"),
    ([[{"b64_json": "first"}], SuperResolutionError("upscale failed")], "first"),
    ([RuntimeError("worker failed"), SuperResolutionError("upscale failed")], RuntimeError),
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
        if expected is RuntimeError:
            with pytest.raises(RuntimeError, match="No image worker succeeded"):
                dispatcher.generate(request)
        else:
            assert dispatcher.generate(request) == [{"b64_json": expected}]
        assert completed == ["0", "1"]
        assert dispatcher.active_count == 0
    finally:
        dispatcher.close()


@pytest.mark.parametrize("other_failure,status,code", [
    (PreSubmissionRejection("lease_conflict"), 503, "upscale_failed"),
    (LeaseBusy("lease no longer active"), 502, "image_generation_failed"),
    (RuntimeError("upstream result unknown"), 502, "image_generation_failed"),
    (None, 502, "image_generation_failed"),
])
def test_mixed_upscale_failure_uses_request_outcome(api, request, monkeypatch, other_failure, status, code):
    app, client = api

    def run(identifier, _payload):
        if identifier == "0":
            raise SuperResolutionError("upscale failed")
        if other_failure is not None:
            raise other_failure
        pytest.fail("failed executor submission started a worker")

    dispatcher = Dispatcher(run_image=run, load_accounts=lambda: accounts(2))
    request.addfinalizer(dispatcher.close)
    if other_failure is None:
        submit = dispatcher._executor.submit

        def submit_first(function, reservation, payload):
            if reservation.identifier == "1":
                raise RuntimeError("executor unavailable")
            return submit(function, reservation, payload)

        monkeypatch.setattr(dispatcher._executor, "submit", submit_first)
    app.state.generate = dispatcher.generate
    response = post(client, n=2)
    assert response.status_code == status and response.json()["error"]["code"] == code
    assert dispatcher.active_count == 0


def test_partial_executor_submission_keeps_completed_image_and_releases_slots(monkeypatch, caplog):
    from tests.test_http_admission_stop import admission

    caplog.set_level("INFO", logger="uvicorn.error")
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
        assert admission(caplog)["stop_reason"] == "submit_failed"
        monkeypatch.setattr(dispatcher._executor, "submit", original_submit)
        assert len(dispatcher.generate(ImageRequest(prompt="Draw a tree", n=3))) == 3
        assert dispatcher.active_count == 0
    finally:
        dispatcher.close()


@pytest.mark.parametrize("fail_on", [1, 2])
def test_failed_enqueue_cannot_run_when_already_in_executor_queue(monkeypatch, fail_on):
    first_finished = Event()
    calls, adjustments = [], 0
    submit_error = RuntimeError("thread start failed after enqueue")

    def run(identifier, _payload):
        assert first_finished.wait(2)
        calls.append(identifier)
        return [{"b64_json": identifier}]

    dispatcher = Dispatcher(2, run_image=run, load_accounts=lambda: accounts(2))
    adjust = dispatcher._executor._adjust_thread_count

    def adjust_or_fail():
        nonlocal adjustments
        adjustments += 1
        if adjustments == fail_on:
            first_finished.set()
            raise submit_error
        adjust()

    monkeypatch.setattr(dispatcher._executor, "_adjust_thread_count", adjust_or_fail)
    try:
        payload = ImageRequest(prompt="tree", n=2)
        if fail_on == 1:
            with pytest.raises(RuntimeError, match="No image worker succeeded") as caught:
                dispatcher.generate(payload)
            assert caught.value.__cause__ is submit_error
            assert not calls and dispatcher.active_count == 0
            # A new submission starts a thread that also drains the failed wrapper.
            assert len(dispatcher.generate(payload)) == 2
        else:
            assert dispatcher.generate(payload) == [{"b64_json": "0"}]
    finally:
        first_finished.set()
        dispatcher.close()
    assert sorted(calls) == (["0", "1"] if fail_on == 1 else ["0"])
    assert dispatcher.active_count == 0


@pytest.mark.parametrize("managed", [False, True])
def test_initial_claim_conflict_has_explicit_pre_submission_evidence(monkeypatch, managed):
    def busy(*_args, **_kwargs):
        raise LeaseBusy("account busy")

    monkeypatch.setattr(http_dispatch.http_managed, "claim_generation", busy if managed else lambda *_: None)
    monkeypatch.setattr(http_dispatch, "claim_account", busy)
    with pytest.raises(PreSubmissionRejection, match="lease_conflict"):
        http_dispatch.run_image("first", ImageRequest(prompt="tree"))


@pytest.mark.parametrize("settlement", ["released", "unconfirmed", "revoked"])
def test_worker_quota_response_requires_durable_unsubmitted_evidence(monkeypatch, settlement):
    work = SimpleNamespace(purpose="generate", account_id="test", lease_id="lease")
    worker = SimpleNamespace(returncode=1, communicate=lambda *_a, **_kw: ("quota_stale\n", ""))
    monkeypatch.setattr(http_dispatch.subprocess, "Popen", lambda *_a, **_kw: worker)
    monkeypatch.setattr(http_dispatch.http_managed, "can_finish", lambda _: True)

    def finish(_work, code, *, exit_code, require_unsubmitted):
        assert code == "quota_stale" and exit_code == 1 and require_unsubmitted
        return settlement

    monkeypatch.setattr(http_dispatch.http_managed_usage, "finish", finish)
    with pytest.raises(RuntimeError) as rejected:
        http_dispatch.run_managed(work)
    assert isinstance(rejected.value, PreSubmissionRejection) == (settlement == "released")


@pytest.mark.parametrize("editing", [False, True])
@pytest.mark.parametrize("completed", [0, 1])
def test_reservation_failure_preserves_completed_images(api, request, editing, completed):
    app, client = api
    load = Mock(side_effect=[accounts(1)] * completed + [StoreUnavailable()])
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


@pytest.mark.parametrize("failure", [CapacityError("no capacity"), NoAccountsConfigured()])
def test_final_reselection_rejection_preserves_existing_images(api, request, monkeypatch, failure):
    app, client = api
    dispatched = []

    def run(identifier, _payload):
        dispatched.append(identifier)
        if identifier == "1":
            raise PreSubmissionRejection("lease_conflict")
        return [IMAGE]

    dispatcher = Dispatcher(run_image=run, load_accounts=lambda: accounts(2))
    request.addfinalizer(dispatcher.close)
    reserve = dispatcher._reserve

    def reserve_until_retry(count, excluded, timings, check_deadline):
        if excluded:
            raise failure
        return reserve(count, excluded, timings, check_deadline)

    monkeypatch.setattr(dispatcher, "_reserve", reserve_until_retry)
    app.state.generate = dispatcher.generate
    response = post(client, n=2)
    assert response.status_code == 200 and response.json()["data"] == [IMAGE]
    assert sorted(dispatched) == ["0", "1"]
    assert not dispatcher.active_count


@pytest.mark.parametrize("editing", [False, True])
def test_malformed_legacy_quota_hint_keeps_healthy_accounts_available(api, request, editing):
    app, client = api
    rows = accounts(2)
    rows[0]["restore_at"] = 10**400
    run = Mock(return_value=[IMAGE])
    dispatcher = Dispatcher(run_image=run, load_accounts=lambda: rows)
    request.addfinalizer(dispatcher.close)
    app.state.generate = dispatcher.generate
    response = edit(client, fields={"n": 1}, headers=HEADERS) if editing else post(client)
    assert response.status_code == 200 and response.json()["data"] == [IMAGE]
    assert run.call_args.args[0] == "1"
    assert dispatcher.active_count == 0


@pytest.mark.parametrize("outcome", ["timeout", "signal", "success", "error"])
def test_worker_lease_is_retained_only_for_uncertain_exit(monkeypatch, outcome):
    events = []
    monkeypatch.setenv("CGIMG_TASK_TIMEOUT", "20")
    monkeypatch.setattr(http_dispatch, "time", SimpleNamespace(monotonic=lambda: 100.0,
                                                              time=http_dispatch.time.time))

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
