"""Verify the last locally available image through the real managed worker path."""
import base64
import time
from urllib.parse import urlsplit

import pytest

from cgimg import http_accounts as store, http_generate as adapter, http_managed as managed
from cgimg import http_managed_usage as usage, http_upstream as upstream
from cgimg.http_api import ImageEditRequest
from cgimg.http_capacity import PreSubmissionRejection
from cgimg.http_leases import LeaseBusy
from cgimg.http_quota_preflight import preflight_last_image
from tests.test_http_managed import command, receipt, receive
from tests.test_http_quota_recheck import FREE, ME, clock
from tests.test_http_web_models import PREPARE, SUBMIT, Response, backend, image_result

IDENTITY = "/backend-api/me"
ACCOUNT = "/backend-api/accounts/check/v4-2023-04-27"
QUOTA = "/backend-api/conversation/init"


def claim(last_remaining, reset):
    receive(command())
    validation = managed.claim_maintenance()
    managed.complete_validation(validation, upstream.Proof(ME["id"], ME["email"], FREE["account_id"],
                                                           last_remaining, reset, 5))
    return managed.claim_generation(validation.account_id, 90)


@pytest.mark.parametrize("cached,fresh,rejection,diagnostic", [
    (2, None, None, None),
    (1, 0, "quota_zero", "quota_exhausted"),
    (1, 1, None, None),
    (1, 3, None, None),
    (1, None, None, None),
    (1, 429, "quota_stale", "upstream_429"),
    (1, "timeout", "quota_stale", "upstream_timeout"),
])
def test_last_image_preflight_precedes_upload_and_submit(clock, monkeypatch, backend, cached, fresh, rejection, diagnostic):
    old_reset = managed.timestamp(clock[0] + 600)
    work = claim(cached, old_reset)
    old_checked = receipt()["quota_checked_at"]
    clock[0] += 10
    reset = managed.timestamp(clock[0] + 3600)
    calls = []

    def request(method, url, **kwargs):
        path = urlsplit(url).path
        calls.append(path)
        response = Response()
        if path in {IDENTITY, ACCOUNT, QUOTA}:
            assert 0 < kwargs["timeout"] <= 20
            expected_method = "POST" if path == QUOTA else "GET"
            assert (urlsplit(url).hostname, method) == ("chatgpt.com", expected_method)
        if path == IDENTITY:
            response.json = lambda: ME
        elif path == ACCOUNT:
            response.json = lambda: {"accounts": {"default": {"account": FREE}}}
        elif path == QUOTA:
            if fresh == 429:
                response.status_code, response.text, response.headers = 429, "{}", {"Retry-After": "120"}
            elif fresh == "timeout":
                raise TimeoutError("synthetic transport timeout")
            else:
                limits = [] if fresh is None else [
                    {"feature_name": "image_gen", "remaining": fresh, "total": 5, "reset_after": reset}]
                response.json = lambda: {"limits_progress": limits}
        return response

    backend.session.request = request
    backend.session.get = lambda url, **kwargs: backend.session.request("GET", url, **kwargs)
    monkeypatch.setattr(upstream, "_new_backend", lambda token, lease: upstream.install_hooks(backend, lease))
    encoded = image_result().data[0]["b64_json"]
    backend._upload_image = lambda *_: calls.append("upload") or {
        "file_id": "file-fixture", "file_name": "fixture.png", "mime_type": "image/png", "width": 4,
        "height": 4, "file_size": len(base64.b64decode(encoded)),
    }
    backend.resolve_conversation_image_urls = lambda *a, **k: ["https://example.test/fixture.png"]
    backend.download_image_bytes = lambda _: [base64.b64decode(encoded)]
    payload = ImageEditRequest(prompt="Draw a flower.", reference_images=("data:image/png;base64," + encoded,))
    probe_calls = [IDENTITY, ACCOUNT, QUOTA] if cached == 1 else []

    if rejection:
        with pytest.raises(PreSubmissionRejection, match=rejection):
            adapter.generate_images(payload, work)
        assert calls == probe_calls
        assert not managed.may_have_submitted(work)
        assert usage.finish(work, rejection, require_unsubmitted=True) == "released"
        row = receipt()
        event, = row["recent_usage"]
        assert event["charge"] == "unused" and event["diagnostic"]["code"] == diagnostic
        assert row["quota_remaining"] == (0 if fresh == 0 else None)
        assert row["state"] == "quota_wait"
        assert store.load_dispatch_accounts() == []
        assert managed.claim_maintenance() is None
        delay = 3600 if fresh == 0 else 120 if fresh == 429 else 60
        assert row["quota_recheck_not_before"] == managed.timestamp(clock[0] + delay)
    else:
        assert adapter.generate_images(payload, work)[0]["b64_json"]
        assert calls == probe_calls + ["upload", PREPARE, SUBMIT]
        assert usage.finish(work) == "released"
        row = receipt()
        event, = row["recent_usage"]
        effective_remaining = fresh if cached == 1 else cached
        if effective_remaining is None:
            assert row["quota_remaining"] is None and row["quota_mode"] == "unreported"
            assert (event["charge"], event.get("cycle_reset_at"), event.get("slot")) == ("used", None, None)
        else:
            assert row["quota_remaining"] == effective_remaining - 1
            assert (event["charge"], event["cycle_reset_at"], event["slot"]) == (
                "used", reset if cached == 1 else old_reset, 5 - effective_remaining + 1)
        assert row["quota_checked_at"] == (managed.timestamp(clock[0], timespec="microseconds")
                                           if cached == 1 else old_checked)


@pytest.mark.parametrize("transition", ["new_revision", "expired", "credential_rotation"])
def test_last_image_preflight_fences_lease_changes(clock, monkeypatch, backend, transition):
    work = claim(1, None)

    def new_proof(*_):
        if transition == "new_revision":
            receive(command(2, reason="reauthorize"))
        elif transition == "credential_rotation":
            other_snapshot = managed.open_work(work.account_id, work.lease_id)
            managed.rotate(other_snapshot, {"access_token": "rotated"})
        else:
            clock[0] += 90
        return upstream.Proof(ME["id"], ME["email"], FREE["account_id"], 0, None)

    monkeypatch.setattr("cgimg.http_quota_preflight.read_binding_proof", new_proof)
    with pytest.raises(LeaseBusy, match="no longer"):
        preflight_last_image(work, backend)
    assert store._read_all()[0][managed.M]["quota_remaining"] == 1
    assert not managed.may_have_submitted(work)


@pytest.mark.parametrize("mismatch", ["user", "email", "workspace"])
def test_last_image_preflight_quarantines_mismatched_identity_before_reading_quota(clock, backend, mismatch):
    work = claim(1, None)
    backend._get_me = lambda: ME | (
        {"id": "other-user"} if mismatch == "user" else
        {"email": "other@example.test"} if mismatch == "email" else {})
    backend._get_default_account = lambda: FREE | {"account_id": "other-workspace"}
    backend._get_conversation_init = lambda: pytest.fail("A mismatched account cannot be checked for quota")
    with pytest.raises(managed.UpstreamIssue) as raised:
        preflight_last_image(work, backend)
    assert raised.value.code == "identity_mismatch"
    assert not managed.may_have_submitted(work)
    assert usage.finish(work, "worker_failed", exit_code=1) == "released"
    assert receipt()["state"] == "review_required"


def test_last_image_preflight_uses_new_credential_revision_and_pause_blocks_submit(clock, monkeypatch, backend):
    work = claim(1, None)
    managed.rotate(work, {"access_token": "rotated"})
    assert work.credential_revision == 2
    clock[0] += 2
    monkeypatch.setattr("cgimg.http_quota_preflight.read_binding_proof", lambda *_: upstream.Proof(
        ME["id"], ME["email"], FREE["account_id"], 1, None))
    preflight_last_image(work, backend)
    assert receipt()["quota_checked_at"] == managed.timestamp(clock[0], timespec="microseconds")
    receive(command(2, state="paused", reason="operator_pause"))
    with pytest.raises(LeaseBusy, match="no longer valid"):
        managed.mark_submit(work)


def test_last_image_preflight_respects_the_request_deadline(clock, monkeypatch, backend):
    work = claim(1, None)
    now = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    work.deadline = 102.0
    calls = []

    def request(method, url, **kwargs):
        calls.append((urlsplit(url).path, kwargs["timeout"]))
        now[0] += 2
        response = Response()
        response.json = lambda: ME
        return response

    backend.session.request = request
    backend.session.get = lambda url, **kwargs: backend.session.request("GET", url, **kwargs)
    with pytest.raises(PreSubmissionRejection, match="quota_stale"):
        preflight_last_image(work, backend)
    assert calls == [(IDENTITY, 2.0)]
    assert backend.session.request is request
    assert not managed.may_have_submitted(work)
