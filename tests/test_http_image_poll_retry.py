"""Offline coverage for managed recovery of a submitted image result."""
from types import SimpleNamespace
from uuid import uuid4

import pytest

from cgimg import http_generate as adapter, http_managed as managed, http_managed_usage as usage
from cgimg import http_upstream as upstream, http_upstream_transport as transport
from cgimg import http_managed_lease
from cgimg.http_api import ImageRequest
from cgimg.http_leases import LeaseBusy
from services import openai_backend_api as vendor
from services.config import config
from tests.test_http_web_models import SUBMIT, Response, backend, generation_work, image_result


@pytest.mark.parametrize("fault,worker_budget,poll_budget,retry_timeouts,final_code", [
    ("502", 8, 20, [60, 7], None),
    ("connection", 80, 10, [60, 9], None),
    ("timeout", 90, 80, [60, 60], None),
    ("zero_retry_after", 80, 10, [60, 9], None),
    ("worker_budget", 1, 20, [60], "upstream_5xx"),
    ("poll_budget", 30, 1, [60], "upstream_5xx"),
    ("overrun_during_sleep", 10, 20, [60], "upstream_5xx"),
    ("double_502", 80, 10, [60, 9], "upstream_5xx"),
    ("502_then_401", 80, 10, [60, 9], "upstream_401"),
    ("third_502", 80, 10, [60, 9, 60], "upstream_5xx"),
    ("503_retry_after", 80, 10, [60], "upstream_5xx"),
    ("503_retry_after_date", 80, 10, [60], "upstream_5xx"),
    ("rate_limit", 80, 10, [60], "upstream_429"),
    ("quota", 80, 10, [60], "quota_exhausted"),
    ("no_auth", 80, 10, [60], "upstream_401"),
    ("forbidden", 80, 10, [60], "upstream_403"),
    ("terminal", 80, 10, [60], "account_deactivated"),
    ("policy_error", 80, 10, [60], "upstream_5xx"),
    ("unsubmitted", 80, 10, [60], "upstream_5xx"),
    ("outside_poll", 80, 10, [60], "upstream_5xx"),
    ("pause", 80, 10, [60], "lease_revoked"),
    ("lease_expired", 80, 10, [60], "lease_revoked"),
    ("stale_credentials", 80, 10, [60], "lease_revoked"),
])
def test_managed_poll_recovers_at_most_one_result_read(
    monkeypatch, tmp_path, backend, fault, worker_budget, poll_budget, retry_timeouts, final_code,
):
    work = generation_work(tmp_path, monkeypatch)
    calls = []
    sleeps = []
    now = [100.0]
    work.deadline = now[0] + worker_budget
    lease_expiry = managed.snapshot(work)[0][managed.L]["expires"]
    encoded = image_result().data[0]["b64_json"]
    poll_url = "https://chatgpt.com/backend-api/conversation/synthetic-task"
    task_url = "https://chatgpt.com/backend-api/tasks"

    def advance(seconds):
        now[0] += seconds
        sleeps.append(seconds)
        row = managed.query("model-test", 1)["row"]
        assert row["state"] == "ready" and row["recent_usage"] == []
        if fault == "pause":
            managed.receive("model-test", 1, {
                "expected_target_instance": "image-test", "operation_id": str(uuid4()),
                "managed_revision": 2, "desired_state": "paused",
                "reason": "operator_pause", "permanent": False,
            }, b"d" * 32)
        elif fault == "lease_expired":
            monkeypatch.setattr(http_managed_lease, "time", SimpleNamespace(time=lambda: lease_expiry + 1))
        elif fault == "stale_credentials":
            managed.rotate(work, {"access_token": "synthetic-rotated", "refresh_token": "new-refresh"})
            work.credential_revision -= 1
        elif fault == "overrun_during_sleep":
            now[0] += worker_budget

    clock = SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0], sleep=advance)
    monkeypatch.setattr(upstream, "time", clock)
    monkeypatch.setattr(transport, "time", clock)
    monkeypatch.setattr(vendor, "time", clock)
    monkeypatch.setitem(config.data, "image_poll_initial_wait_secs", 0)
    monkeypatch.setitem(config.data, "image_check_before_hit_enabled", False)
    monkeypatch.setitem(config.data, "image_settle_enabled", False)
    monkeypatch.setattr(upstream, "refresh_if_due", lambda _: "synthetic-access")
    monkeypatch.setattr(upstream, "_new_backend", lambda _, lease: upstream.install_hooks(backend, lease))
    backend.session.get = lambda url, **kwargs: backend.session.request("GET", url, **kwargs)

    def request(method, url, **kwargs):
        response = Response()
        if url == task_url:
            response.json = lambda: {"tasks": []}
            return response
        if url == "https://chatgpt.com" + SUBMIT:
            assert method == "POST"
            calls.append((method, url))
            return response
        assert method == "GET" and url == poll_url
        assert kwargs["headers"]["Authorization"] == "Bearer synthetic-access"
        assert kwargs["allow_redirects"] is False
        calls.append((method, url, kwargs["timeout"]))
        reads = sum(call[0] == "GET" for call in calls)
        if reads == 1:
            if fault == "connection":
                raise ConnectionError("synthetic private details")
            if fault == "timeout":
                raise TimeoutError("synthetic private details")
        elif reads == 2 and fault not in {"double_502", "502_then_401"}:
            response.json = lambda: {"mapping": {"generated": {"message": {
                "author": {"role": "tool"}, "content": {"parts": [{"asset_pointer": "sediment://test-image"}]},
            }}}}
            return response
        response.status_code = {
            "503_retry_after": 503, "503_retry_after_date": 503, "rate_limit": 429,
            "no_auth": 401, "502_then_401": 502 if reads == 1 else 401, "forbidden": 403,
            "terminal": 403,
        }.get(fault, 502)
        response.headers = {
            "503_retry_after": {"Retry-After": "5"},
            "503_retry_after_date": {"Retry-After": "Fri, 03 Dec 2099 12:50:00 GMT"},
            "zero_retry_after": {"Retry-After": "0"}, "rate_limit": {"Retry-After": "85"},
        }.get(fault, {})
        response.text = {
            "quota": '{"error":{"code":"quota_exhausted"}}',
            "terminal": '{"error":{"code":"account_deactivated"}}',
            "policy_error": '{"error":{"code":"content_policy_violation"}}',
        }.get(fault, "{}")
        return response

    backend.session.request = request

    def outputs(api, _request):
        if fault != "unsubmitted":
            api.session.request("POST", "https://chatgpt.com" + SUBMIT)
        if fault == "outside_poll":
            api._get_conversation("synthetic-task")
        assert api._poll_image_results("synthetic-task", timeout_secs=poll_budget) == ([], ["test-image"])
        if fault == "third_502":
            api._poll_image_results("synthetic-task", timeout_secs=poll_budget)
        yield image_result()

    monkeypatch.setattr(adapter.conversation, "stream_image_outputs", outputs)
    payload = ImageRequest(prompt="synthetic request")
    if final_code is None:
        assert adapter.generate_images(payload, work)[0]["b64_json"] == encoded
        usage.finish(work)
    elif final_code == "lease_revoked":
        with pytest.raises(LeaseBusy):
            adapter.generate_images(payload, work)
        usage.finish(work, "lease_revoked")
    else:
        with pytest.raises(managed.UpstreamIssue) as caught:
            adapter.generate_images(payload, work)
        assert caught.value.code == final_code
        if fault == "rate_limit":
            assert caught.value.delay == 85
        usage.finish(work, "worker_failed", exit_code=1)
    assert [call[2] for call in calls if call[0] == "GET"] == retry_timeouts
    assert sum(call[0] == "POST" for call in calls) == (fault != "unsubmitted")
    interrupted = {"pause", "lease_expired", "overrun_during_sleep", "stale_credentials"}
    assert sleeps == ([1] if len(retry_timeouts) > 1 or fault in interrupted else [])
    row = managed.query("model-test", 1)["row"]
    assert len(row["recent_usage"]) == 1
    event = row["recent_usage"][0]
    if final_code is None:
        assert (event["outcome"], event["charge"], row["quota_remaining"], row["state"]) == ("success", "used", 1, "ready")
        assert row["observation"] is None
    else:
        assert (event["outcome"], event["charge"]) == ("failure", "unused" if fault == "unsubmitted" else "unknown")
