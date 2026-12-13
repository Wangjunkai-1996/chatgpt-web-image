"""Account scheduling checks with controlled concurrency and no upstream calls."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event, Lock

import pytest

from cgimg import http_dispatch
from cgimg.http_api import ImageEditRequest, ImageRequest
from cgimg.http_capacity import PreSubmissionRejection
from cgimg.http_dispatch import CapacityError, Dispatcher
from cgimg.http_image_trace import ImageResultError


CANARY_ID = "52ea5dea-a5c6-11ef-9ab2-325096b39f00"
CONTROL_ID = "52ea5dea-a5c6-11ef-9ab2-325096b39f01"


def accounts(count):
    return [{"_cgimg_http_id": str(i), "user_id": f"user-{i}",
             "email": f"user-{i}@example.test", "access_token": f"token-{i}"}
            for i in range(count)]


def payload(n=1):
    return ImageRequest(prompt="Draw a tree", n=n)


def image(account_id):
    return [{"b64_json": account_id}]


class BlockingRunner:
    def __init__(self, goal):
        self.goal = goal
        self.entered, self.release = Event(), Event()
        self.lock, self.active, self.calls = Lock(), set(), []
        self.peak = 0

    def __call__(self, account_id, request):
        assert request.n == 1
        with self.lock:
            assert account_id not in self.active, "same account ran concurrently"
            self.active.add(account_id)
            self.calls.append(account_id)
            self.peak = max(self.peak, len(self.active))
            if len(self.calls) >= self.goal:
                self.entered.set()
        try:
            assert self.release.wait(5), "test did not release worker"
            return image(account_id)
        finally:
            with self.lock:
                self.active.remove(account_id)


@pytest.fixture
def make_dispatcher():
    created = []

    def make(rows, run, limit=4, batch_concurrency=4, **settings):
        dispatcher = Dispatcher(max_concurrency=limit, run_image=run,
                                load_accounts=lambda: rows, batch_concurrency=batch_concurrency, **settings)
        created.append(dispatcher)
        return dispatcher

    yield make
    for dispatcher in created:
        dispatcher.close()


def test_one_four_image_request_runs_four_accounts_simultaneously(make_dispatcher):
    run = BlockingRunner(4)
    dispatcher = make_dispatcher(accounts(4), run)
    with ThreadPoolExecutor(max_workers=1) as callers:
        future = callers.submit(dispatcher.generate, payload(4))
        try:
            assert run.entered.wait(5), "four independent images did not start"
            assert dispatcher.active_count == 4
            assert run.peak == 4 and len(set(run.calls)) == 4
        finally:
            run.release.set()
        assert len(future.result(timeout=5)) == 4
    assert dispatcher.active_count == 0


def test_confirmed_quota_accounts_are_reserved_before_unreported_accounts(make_dispatcher):
    rows = accounts(2)
    rows[0]["_cgimg_managed"] = {"quota_remaining": None, "quota_mode": "unreported"}
    rows[1]["last_quota"] = 2
    dispatcher = make_dispatcher(rows, lambda identifier, _: image(identifier), limit=1)
    chosen = dispatcher._reserve(1, set(), {"pool_lock_wait_ms": 0})
    assert chosen[0].identifier == "1"


def test_serial_batches_share_global_capacity(make_dispatcher):
    run = BlockingRunner(2)
    dispatcher = make_dispatcher(accounts(4), run, limit=2, batch_concurrency=1)
    with ThreadPoolExecutor(max_workers=2) as callers:
        tasks = [callers.submit(dispatcher.generate, payload(4)) for _ in range(2)]
        try:
            assert run.entered.wait(5)
            assert dispatcher.active_count == 2
            with pytest.raises(CapacityError, match="All image workers are busy"):
                dispatcher.generate(payload(4))
        finally:
            run.release.set()
        assert [len(task.result(timeout=5)) for task in tasks] == [4, 4]
    assert run.peak == 2 and len(run.calls) == 8


@pytest.mark.parametrize("canary_percent", [0, 100])
def test_started_batch_waits_for_capacity(make_dispatcher, monkeypatch, canary_percent):
    blocker_started, release_blocker, waiting = Event(), Event(), Event()
    events = []
    monkeypatch.setattr(http_dispatch, "log_admission", lambda entry, correlation, **_: events.append(entry))

    def run(identifier, request):
        if request.prompt == "other job":
            blocker_started.set()
            assert release_blocker.wait(5)
        return image(identifier)

    dispatcher = make_dispatcher(accounts(1), run, limit=1, batch_concurrency=1,
                                 batch_two_canary_percent=canary_percent)
    submit_batch, wait = dispatcher._submit_batch, dispatcher._lock.wait
    with ThreadPoolExecutor(max_workers=2) as callers:
        def submit_with_competitor(reservations, request):
            futures, error = submit_batch(reservations, request)
            if request.n == 4 and not blocker_started.is_set():
                next(iter(futures)).result(timeout=5)
                callers.submit(dispatcher.generate, ImageRequest(prompt="other job"))
                assert blocker_started.wait(5)
            return futures, error

        def observe_wait(timeout):
            waiting.set()
            return wait(timeout)

        monkeypatch.setattr(dispatcher, "_submit_batch", submit_with_competitor)
        monkeypatch.setattr(dispatcher._lock, "wait", observe_wait)
        request = payload(4)
        request._sub2api_request_id = CANARY_ID
        task = callers.submit(dispatcher.generate, request)
        try:
            assert waiting.wait(5)
        finally:
            release_blocker.set()
        assert task.result(timeout=5) == image("0") * 4
    event, = [entry for entry in events if entry["event"] == "image_request_admission" and entry["requested_images"] == 4]
    assert event["batch_concurrency"] == (2 if canary_percent else 1)
    assert event["cohort"] == ("batch_two" if canary_percent else "control")
    assert event["max_wave_size"] == 1
    assert event["continuation_wait_ms"] > 0
    assert event["initial_wait_ms"] == event["pool_lock_wait_ms"] == 0


def test_batch_two_canary_selects_only_static_four_image_generations(make_dispatcher):
    dispatcher = make_dispatcher(accounts(4), lambda identifier, _: image(identifier),
                                 batch_concurrency=1, batch_two_canary_percent=10)
    for request, correlation, cohort in (
        (payload(4), CANARY_ID.upper(), "batch_two"),
        (payload(4), CONTROL_ID, "control"),
        (payload(4), None, "control"),
        (payload(4), "invalid", "control"),
        (payload(), CANARY_ID, "ineligible"),
        (payload(3), CANARY_ID, "ineligible"),
        (ImageRequest(prompt="tree", model="gpt-image-2.6-flare", output_format="gif", n=4),
         CANARY_ID, "ineligible"),
        (ImageEditRequest(prompt="tree", n=4, reference_images=("data:image/png;base64,aA==",)),
         CANARY_ID, "ineligible"),
    ):
        request._sub2api_request_id = correlation
        assert dispatcher._batch_cohort(request) == cohort


def test_batch_two_canary_keeps_confirmed_sibling_when_result_is_unknown(make_dispatcher, monkeypatch):
    run = BlockingRunner(2)
    events = []
    monkeypatch.setattr(http_dispatch, "log_admission", lambda entry, correlation, **_: events.append(entry))

    def run_with_timeout(identifier, request):
        result = run(identifier, request)
        if identifier == "0":
            raise ImageResultError("result_poll_timeout")
        return result

    dispatcher = make_dispatcher(accounts(4), run_with_timeout, batch_concurrency=1, batch_two_canary_percent=10)
    request = payload(4)
    request._sub2api_request_id = CANARY_ID
    with ThreadPoolExecutor(max_workers=1) as callers:
        future = callers.submit(dispatcher.generate, request)
        try:
            assert run.entered.wait(5)
            assert run.peak == dispatcher.active_count == 2
        finally:
            run.release.set()
        assert future.result(timeout=5) == image("1")
    assert sorted(run.calls) == ["0", "1"]
    event, = [entry for entry in events if entry["event"] == "image_request_admission"]
    assert event["max_wave_size"] == 2


@pytest.mark.parametrize("uncertain", [False, True])
def test_serial_batch_replaces_only_verified_unsubmitted_work(make_dispatcher, uncertain):
    calls = []

    def run(identifier, request):
        calls.append(identifier)
        if identifier == "0":
            raise PreSubmissionRejection("quota_zero")
        if uncertain and identifier == "2":
            raise RuntimeError("upstream result unknown")
        return image(identifier)

    dispatcher = make_dispatcher(accounts(5), run, batch_concurrency=1)
    if uncertain:
        assert dispatcher.generate(payload(4)) == image("1")
        assert calls == ["0", "1", "2"]
    else:
        assert dispatcher.generate(payload(4)) == [*image("1"), *image("2"), *image("3"), *image("4")]
        assert calls == ["0", "1", "2", "3", "4"]
    assert dispatcher.active_count == 0


def test_upscale_requests_do_not_serialize_upstream_generation(make_dispatcher):
    run = BlockingRunner(3)
    dispatcher = make_dispatcher(accounts(4), lambda account, req: run(account, req) if req.upscale else image(account))
    request = ImageRequest(prompt="a tree", n=2, upscale=True)
    with ThreadPoolExecutor(max_workers=2) as callers:
        first = callers.submit(dispatcher.generate, request)
        second = callers.submit(dispatcher.generate, request.model_copy(update={"n": 1}))
        try:
            assert run.entered.wait(5)
            assert len(dispatcher.generate(payload())) == 1
        finally:
            run.release.set()
        assert len(first.result(timeout=5)) == 2
        assert len(second.result(timeout=5)) == 1
    assert run.peak == 3


def test_separate_requests_run_on_different_accounts(make_dispatcher):
    run = BlockingRunner(2)
    dispatcher = make_dispatcher(accounts(2), run)
    with ThreadPoolExecutor(max_workers=2) as callers:
        futures = [callers.submit(dispatcher.generate, payload()) for _ in range(2)]
        try:
            assert run.entered.wait(5)
            assert len(set(run.calls)) == 2 and run.peak == 2
        finally:
            run.release.set()
        assert all(len(f.result(timeout=5)) == 1 for f in futures)


@pytest.mark.parametrize("case", ["single", "limit", "user_id", "email", "access_token"])
def test_busy_or_duplicate_accounts_cannot_exceed_capacity(make_dispatcher, case):
    rows = accounts(1 if case == "single" else 2)
    if case in {"user_id", "email", "access_token"}:
        rows[1][case] = rows[0][case].upper() if case == "email" else rows[0][case]
    run = BlockingRunner(1)
    dispatcher = make_dispatcher(rows, run, limit=1 if case == "limit" else 4)
    with ThreadPoolExecutor(max_workers=1) as callers:
        first = callers.submit(dispatcher.generate, payload())
        try:
            assert run.entered.wait(5)
            with pytest.raises(CapacityError) as rejected:
                dispatcher.generate(payload())
            snapshot = rejected.value.snapshot
            assert snapshot["active_workers"] == 1
            if case == "limit":
                assert snapshot["reason"] == "worker_limit" and "candidate_rows" not in snapshot
            elif case == "single":
                assert snapshot["excluded_rows"] == {"active_worker": 1}
            else:
                assert snapshot["excluded_rows"] == {"active_worker": 1, "alias_conflict": 1}
            assert len(run.calls) == 1 and dispatcher.active_count == 1
        finally:
            run.release.set()
        assert len(first.result(timeout=5)) == 1
    assert len(dispatcher.generate(payload())) == 1


def test_future_quota_reset_is_skipped_without_probing(make_dispatcher):
    rows, calls = accounts(2), []
    rows[0]["restore_at"] = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

    def run(account_id, request):
        calls.append(account_id)
        return image(account_id)

    dispatcher = make_dispatcher(rows, run)
    assert dispatcher.generate(payload()) == image("1")
    assert calls == ["1"]


def test_failure_releases_account_and_global_slot(make_dispatcher):
    calls = []

    def run(account_id, request):
        calls.append(account_id)
        if len(calls) == 1:
            raise RuntimeError("simulated upstream failure")
        return image(account_id)

    dispatcher = make_dispatcher(accounts(1), run, limit=1)
    with pytest.raises(RuntimeError):
        dispatcher.generate(payload())
    assert dispatcher.active_count == 0
    assert dispatcher.generate(payload()) == image("0")
    assert calls == ["0", "0"]


def test_partial_failure_keeps_images_without_retrying_failed_work(make_dispatcher):
    calls, guard = [], Lock()

    def run(account_id, request):
        with guard:
            calls.append(account_id)
        if account_id == "0":
            raise RuntimeError("simulated upstream failure")
        return image(account_id)

    dispatcher = make_dispatcher(accounts(3), run)
    results = dispatcher.generate(payload(3))
    assert {item["b64_json"] for item in results} == {"1", "2"}
    assert sorted(calls) == ["0", "1", "2"]
    assert dispatcher.active_count == 0


@pytest.mark.parametrize("other_fails", [False, True])
def test_submission_preflight_retry_skips_alias_and_stops_on_ambiguous_failure(make_dispatcher, other_fails):
    rows = accounts(5)
    rows[2]["email"] = rows[0]["email"]
    calls = []

    def run(identifier, _payload):
        calls.append(identifier)
        if identifier == "0":
            raise PreSubmissionRejection("lease_conflict")
        if identifier == "1" and other_fails:
            raise RuntimeError("upstream result unknown")
        return image(identifier)

    dispatcher = make_dispatcher(rows, run)
    if other_fails:
        with pytest.raises(RuntimeError, match="No image worker succeeded"):
            dispatcher.generate(payload(2))
        assert sorted(calls) == ["0", "1"]
    else:
        assert {item["b64_json"] for item in dispatcher.generate(payload(2))} == {"1", "3"}
        assert sorted(calls) == ["0", "1", "3"]
    assert dispatcher.active_count == 0


@pytest.mark.parametrize("count", [1, 4])
def test_submission_preflight_retries_share_three_rounds(make_dispatcher, count):
    calls = []

    def run(identifier, _payload):
        calls.append(identifier)
        reason = ("lease_conflict", "quota_zero", "quota_stale")[int(identifier) % 3]
        raise PreSubmissionRejection(reason)

    dispatcher = make_dispatcher(accounts(5 * count), run)
    with pytest.raises(CapacityError, match="eligibility changed"):
        dispatcher.generate(payload(count))
    assert sorted(calls, key=int) == [str(i) for i in range(4 * count)]
    assert dispatcher.active_count == 0


def test_one_account_completes_four_images_sequentially(make_dispatcher):
    calls = []

    def run(account_id, request):
        assert request.n == 1
        calls.append(account_id)
        return image(account_id)

    dispatcher = make_dispatcher(accounts(1), run)
    assert len(dispatcher.generate(payload(4))) == 4
    assert calls == ["0"] * 4
    assert dispatcher.active_count == 0


def test_malformed_refresh_error_hint_does_not_leak_reservations(make_dispatcher):
    rows, calls = accounts(2), []
    rows[1]["refresh_error_at"] = {"invalid": "timestamp"}

    def run(account_id, request):
        calls.append(account_id)
        return image(account_id)

    dispatcher = make_dispatcher(rows, run)
    result = dispatcher.generate(payload(2))
    assert 1 <= len(result) <= 2
    assert calls and set(calls) == {"0"}
    assert dispatcher.active_count == 0
