"""Exercise clock jumps across several deadlines, without real sleeps."""
from collections import Counter
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cgimg import http_dispatch as dispatch
from tests.test_http_dispatch import accounts, image, make_dispatcher, payload
from tests.test_http_request_deadline import clock


@pytest.fixture
def scheduler(make_dispatcher, monkeypatch):
    runner = Mock(return_value=image("0"))
    dispatcher = make_dispatcher([], runner, limit=1, batch_concurrency=1, admission_wait_secs=1)
    dispatcher._load = None
    load = Mock(side_effect=dispatch.PoolLockBusy)
    monkeypatch.setattr(dispatch, "load_dispatch_pool", load)
    events = []
    monkeypatch.setattr(dispatch, "log_admission", lambda event, *_a, **_kw: events.append(event))
    return dispatcher, runner, load, events


@pytest.mark.parametrize("request_secs,storage_secs,reason", [
    (1.1, 0.125, "pool_lock_busy"),
    (1.1, 0.5, "worker_limit"),
    (0.875, 0.5, "request_deadline"),
    (1.0, 0.25, "request_deadline"),
])
def test_first_deadline_wins_when_wakeup_is_late(
        scheduler, clock, monkeypatch, request_secs, storage_secs, reason):
    dispatcher, runner, load, events = scheduler
    dispatcher._active["other"] = dispatch.Reservation("other", set())
    monkeypatch.setattr(dispatch, "_LOCK_WAIT_SECS", storage_secs)
    request = payload()
    request._deadline = clock.now + request_secs

    def wake(timeout):
        assert dispatcher._waiting_for_admission == 1
        if dispatcher._active:
            dispatcher._active.clear()
            clock.now += 0.75
        else:
            assert dispatcher._storage_waiters == 1
            assert 0 < timeout <= dispatch._LOCK_RECHECK_SECS
            clock.now += 0.5

    monkeypatch.setattr(dispatcher._lock, "wait", wake)
    error = dispatch.RequestDeadlineExceeded if reason == "request_deadline" else dispatch.CapacityError
    with pytest.raises(error):
        dispatcher.generate(request)
    assert events[0]["stop_reason"] == reason
    assert events[0]["initial_wait_ms"] == 750
    assert events[0]["pool_lock_wait_ms"] == 500
    assert not dispatcher._waiting_for_admission and not dispatcher._storage_waiters
    assert not dispatcher._last_used and not dispatcher._active
    runner.assert_not_called()
    load.assert_called_once_with(blocking=False)


@pytest.mark.parametrize("configured", [0, 1])
@pytest.mark.parametrize("queued", [False, True])
def test_slow_snapshot_cannot_override_deadline(scheduler, clock, monkeypatch, configured, queued):
    dispatcher, runner, load, events = scheduler
    wake = Mock(side_effect=lambda timeout: dispatcher._active.clear())
    monkeypatch.setattr(dispatcher._lock, "wait", wake)
    if queued:
        dispatcher._active["other"] = dispatch.Reservation("other", set())

    def read(**kwargs):
        clock.now += 2 if queued else 11
        return SimpleNamespace(rows=accounts(configured), candidates=accounts(configured),
                               excluded=Counter(), configured=configured, lock_wait_ms=0)

    load.side_effect = read
    with pytest.raises(dispatch.CapacityError if queued else dispatch.RequestDeadlineExceeded):
        dispatcher.generate(payload())
    assert events[0]["stop_reason"] == ("worker_limit" if queued else "request_deadline")
    assert wake.call_count == int(queued) and dispatcher._waiting_for_admission == 0
    assert not dispatcher._active and not dispatcher._last_used
    runner.assert_not_called()


@pytest.mark.parametrize("occupied,requests", [(1, 0), (0, 6)])
def test_full_waiter_limit_does_not_consume_admission_slot(scheduler, monkeypatch, occupied, requests):
    dispatcher, runner, load, events = scheduler
    dispatcher._storage_waiters = occupied
    dispatcher._active_requests = requests
    monkeypatch.setattr(dispatcher._lock, "wait", lambda *_: pytest.fail("unexpected wait"))
    with pytest.raises(dispatch.CapacityError):
        dispatcher.generate(payload())
    assert events[0]["stop_reason"] == "pool_lock_busy"
    assert dispatcher._storage_waiters == occupied
    assert dispatcher._active_requests == requests
    assert not dispatcher._waiting_for_admission
    runner.assert_not_called()
    load.assert_called_once_with(blocking=False)


def test_storage_budget_is_shared_across_batches(scheduler, clock, monkeypatch):
    dispatcher, runner, load, events = scheduler
    monkeypatch.setattr(dispatch, "_LOCK_WAIT_SECS", 0.125)
    monkeypatch.setattr(dispatch, "_PARTIAL_LOCK_WAIT_SECS", 0.125)
    monkeypatch.setattr(dispatch, "_LOCK_RECHECK_SECS", 0.0625)
    load.side_effect = [dispatch.PoolLockBusy,
                        SimpleNamespace(rows=accounts(1), candidates=accounts(1), configured=1,
                                        excluded=Counter(), lock_wait_ms=0), dispatch.PoolLockBusy]

    def wake(timeout):
        assert timeout == 0.0625
        clock.now += timeout

    monkeypatch.setattr(dispatcher._lock, "wait", wake)
    assert dispatcher.generate(payload(2)) == image("0")
    assert events[0]["stop_reason"] == "pool_lock_busy"
    assert events[0]["pool_lock_wait_ms"] == 125
    assert events[0]["initial_wait_ms"] == events[0]["continuation_wait_ms"] == 0
    assert load.call_count == 3 and not dispatcher._storage_waiters
    runner.assert_called_once()


@pytest.mark.parametrize("release_after,remaining,expected,stop", [
    (0.25, 2, 4, None),
    (0.7, 2, 1, "pool_lock_busy"),
    (0.25, 0.15, 1, "request_deadline"),
])
def test_batch_after_first_result(scheduler, clock, monkeypatch, release_after, remaining, expected, stop):
    dispatcher, runner, load, events = scheduler
    start = clock.now
    request = payload(4)
    request._deadline = start + remaining

    def snapshot(*, blocking):
        assert not blocking
        if runner.call_count == 1 and clock.now - start < release_after:
            raise dispatch.PoolLockBusy
        return SimpleNamespace(rows=accounts(1), candidates=accounts(1), configured=1,
                               excluded=Counter(), lock_wait_ms=0)

    def wake(timeout):
        assert 0 < timeout <= dispatch._LOCK_RECHECK_SECS
        clock.now += timeout

    load.side_effect = snapshot
    monkeypatch.setattr(dispatcher._lock, "wait", wake)
    assert dispatcher.generate(request) == image("0") * expected
    assert runner.call_count == expected
    assert events[0].get("stop_reason") == stop
    assert events[0]["initial_wait_ms"] == events[0]["continuation_wait_ms"] == 0
    assert not dispatcher._storage_waiters and not dispatcher._active
