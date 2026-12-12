"""One original deadline bounds batches, replacements and both worker paths."""
import json
import time
from types import SimpleNamespace

import pytest

from cgimg import http_api, http_dispatch
from cgimg.http_api import ImageRequest
from cgimg.http_capacity import AuthenticationUnavailable, PreSubmissionRejection, RequestDeadlineExceeded
from cgimg.http_dispatch import Dispatcher
from cgimg.http_image_trace import WORKER_DEADLINE_ENV
from tests.test_http_api import HEADERS, IMAGE, api, post
from tests.test_http_dispatch import accounts
from tests.test_http_edits import post as edit


@pytest.fixture
def clock(monkeypatch):
    value = SimpleNamespace(now=100.0)
    fake = SimpleNamespace(monotonic=lambda: value.now, time=time.time)
    monkeypatch.setattr(http_dispatch, "time", fake)
    monkeypatch.setattr(http_api, "time", fake)
    monkeypatch.setenv("CGIMG_TASK_TIMEOUT", "10")
    return value


def test_replacement_uses_remaining_budget_and_keeps_caller_model_reusable(clock):
    seen = []

    def run(identifier, payload):
        seen.append((identifier, payload._deadline, http_dispatch.remaining_time(payload)))
        if identifier != "3":
            clock.now += 3
            raise PreSubmissionRejection("auth_invalid")
        return [IMAGE]

    dispatcher = Dispatcher(run_image=run, load_accounts=lambda: accounts(4))
    payload = ImageRequest(prompt="tree")
    try:
        assert dispatcher.generate(payload) == [IMAGE]
        assert seen == [("0", 110, 10), ("1", 110, 7), ("2", 110, 4), ("3", 110, 1)]
        assert payload._deadline is None and not dispatcher.active_count
    finally:
        dispatcher.close()


def test_serial_four_image_batch_stops_at_shared_deadline(clock):
    deadlines = []

    def run(_identifier, payload):
        deadlines.append(payload._deadline)
        clock.now += 5
        return [IMAGE]

    dispatcher = Dispatcher(run_image=run, load_accounts=lambda: accounts(4), batch_concurrency=1)
    try:
        assert dispatcher.generate(ImageRequest(prompt="tree", n=4)) == [IMAGE, IMAGE]
        assert deadlines == [110, 110]
        assert dispatcher.active_count == 0
    finally:
        dispatcher.close()


@pytest.mark.parametrize("elapsed,attempts", [(11, 1), (4, 3)])
def test_expired_reselection_does_not_read_pool_or_start_another_worker(clock, elapsed, attempts):
    calls, loads = [], []

    def run(identifier, _payload):
        calls.append(identifier)
        clock.now += elapsed
        raise PreSubmissionRejection("auth_invalid")

    dispatcher = Dispatcher(run_image=run, load_accounts=lambda: loads.append(True) or accounts(5))
    try:
        with pytest.raises(AuthenticationUnavailable):
            dispatcher.generate(ImageRequest(prompt="tree"))
        assert calls == [str(i) for i in range(attempts)]
        assert len(loads) == attempts and not dispatcher.active_count
    finally:
        dispatcher.close()


def test_deadline_keeps_successful_images_without_starting_later_batch(clock):
    calls = []

    def run(identifier, _payload):
        calls.append(identifier)
        clock.now += 11
        return [IMAGE]

    dispatcher = Dispatcher(run_image=run, load_accounts=lambda: accounts(1))
    try:
        assert dispatcher.generate(ImageRequest(prompt="tree", n=3)) == [IMAGE]
        assert calls == ["0"] and not dispatcher.active_count
    finally:
        dispatcher.close()


def test_deadline_after_reservation_releases_slot_without_claim(api, request, monkeypatch, clock):
    app, client = api
    dispatcher = Dispatcher(run_image=lambda *_: pytest.fail("expired worker ran"),
                            load_accounts=lambda: accounts(1))
    request.addfinalizer(dispatcher.close)
    reserve = dispatcher._reserve

    def slow_reserve(*args):
        result = reserve(*args)
        clock.now += 11
        return result

    monkeypatch.setattr(dispatcher, "_reserve", slow_reserve)
    app.state.generate = dispatcher.generate
    response = post(client)
    assert response.status_code == 504
    assert response.json()["error"]["code"] == "image_request_timeout"
    assert "Retry-After" not in response.headers and not dispatcher.active_count


def test_edit_validation_consumes_original_budget(api, monkeypatch, clock):
    app, client = api
    read = http_api.read_edit_request

    async def delayed_read(*args):
        result = await read(*args)
        clock.now += 6
        return result

    monkeypatch.setattr(http_api, "read_edit_request", delayed_read)
    seen = []
    app.state.generate = lambda payload: seen.append(http_dispatch.remaining_time(payload)) or [IMAGE]
    assert edit(client, headers=HEADERS).status_code == 200
    assert seen == [4]


def test_expired_task_never_claims_an_account(monkeypatch, clock):
    monkeypatch.setattr(http_dispatch.http_managed, "claim_generation", lambda *_: pytest.fail("claimed"))
    payload = ImageRequest(prompt="tree")
    payload._deadline = 99
    with pytest.raises(RequestDeadlineExceeded):
        http_dispatch.run_image("account", payload)


def test_managed_spawn_and_communication_keep_absolute_deadline(monkeypatch, clock):
    payload = ImageRequest(prompt="tree")
    payload._deadline = 110
    work = SimpleNamespace(purpose="generate", account_id="test", lease_id="lease")
    seen = {}

    class Process:
        returncode = 0

        def __init__(self, _args, **kwargs):
            seen["deadline"] = kwargs["env"][WORKER_DEADLINE_ENV]
            clock.now += 3

        def communicate(self, _stdin, timeout):
            seen["timeout"] = timeout
            return json.dumps({"data": [IMAGE]}), ""

    monkeypatch.setattr(http_dispatch.subprocess, "Popen", Process)
    monkeypatch.setattr(http_dispatch.http_managed, "can_finish", lambda _: True)
    monkeypatch.setattr(http_dispatch.http_managed_usage, "finish", lambda *_a, **_kw: "released")
    assert http_dispatch.run_managed(work, payload, timeout=99) == [IMAGE]
    assert seen == {"deadline": "110", "timeout": 7}


def test_legacy_claim_time_consumes_budget_and_forwards_deadline(monkeypatch, clock):
    payload = ImageRequest(prompt="tree")
    payload._deadline = 110
    seen = {}
    monkeypatch.setattr(http_dispatch.http_managed, "claim_generation", lambda *_: None)

    def claim(_account, seconds):
        clock.now += 3
        return "lease"

    def run(_args, **kwargs):
        seen.update(timeout=kwargs["timeout"], deadline=kwargs["env"][WORKER_DEADLINE_ENV])
        return SimpleNamespace(returncode=0, stdout=json.dumps({"data": [IMAGE]}))

    monkeypatch.setattr(http_dispatch, "claim_account", claim)
    monkeypatch.setattr(http_dispatch, "release_account", lambda *_: None)
    monkeypatch.setattr(http_dispatch.subprocess, "run", run)
    assert http_dispatch.run_image("test", payload) == [IMAGE]
    assert seen == {"deadline": "110", "timeout": 7}
