"""Image failure diagnostics across the HTTP, worker and usage boundaries."""
from types import SimpleNamespace
import base64
import io
import json

from PIL import Image
import pytest

from cgimg import http_diagnostics as diag, http_dispatch, http_generate, http_managed_usage as usage
from cgimg.http_api import ImageRequest
from cgimg.http_image_trace import REQUEST_ID_HEADER, observe_conversation
from cgimg.http_leases import LeaseBusy
from tests.test_http_api import HEADERS, api
from tests.test_http_dispatch import accounts
from tests.test_http_edits import post as edit

REQUEST_ID = "01234567-89ab-4cde-8f01-23456789abcd"


@pytest.mark.parametrize("editing", [False, True])
@pytest.mark.parametrize("header", [REQUEST_ID.upper(), "invalid-private-id", None])
def test_request_id_does_not_enter_worker_body_or_http_response(api, editing, header):
    app, client = api
    seen = []
    app.state.generate = lambda payload: seen.append(payload) or []
    headers = HEADERS if header is None else {**HEADERS, REQUEST_ID_HEADER: header}
    if editing:
        response = edit(client, headers=headers)
    else:
        response = client.post("/v2/images/generations", headers=headers, json={"prompt": "generate"})
    payload, = seen
    assert payload._sub2api_request_id == (REQUEST_ID if header == REQUEST_ID.upper() else None)
    assert response.status_code == 502
    assert REQUEST_ID_HEADER not in response.headers
    if header is not None:
        assert header.lower() not in response.text.lower() and header.lower() not in payload.model_dump_json().lower()


@pytest.mark.parametrize("events,output_kind,expected,seen_ref", [
    ([{"type": "moderation", "blocked": True}, {"done": True}], "message", "moderation_blocked", False),
    ([{"type": "conversation.event", "tool_invoked": True}], "message", "incomplete_stream", False),
    ([], "message", "empty_stream", False),
    ([{"done": True, "tool_invoked": True}], "message", "image_result_missing", False),
    ([{"done": True, "turn_use_case": "image gen"}], "message", "image_result_missing", False),
    ([{"done": True, "file_ids": ["private-output-id"]}], "message", "image_result_missing", True),
    ([{"done": True, "file_ids": ["private-input-id"], "tool_invoked": False}], "message", "text_only_response", False),
    ([{"done": True}], "result", "missing_image_data", False),
])
def test_terminal_evidence_is_safe_and_does_not_change_usage(monkeypatch, caplog, events, output_kind, expected, seen_ref):
    payload = ImageRequest(prompt="private prompt")
    work = SimpleNamespace(purpose="generate", sub2api_request_id=REQUEST_ID)
    account, lease = {"quota_remaining": 5}, {"possibly_submitted": True}
    usage.begin(account, lease, 0)
    backend = SimpleNamespace(_cgimg_reference_ids={"private-input-id"})
    conversation = http_generate.conversation

    def original(*_args, **_kwargs):
        return iter(events)

    def outputs(_request):
        for _ in conversation.conversation_events(backend):
            pass
        yield SimpleNamespace(kind=output_kind, data=[], text="private upstream reply")

    monkeypatch.setattr(conversation, "conversation_events", original)
    monkeypatch.setattr(http_generate, "stream_image_outputs_with_pool", outputs)
    assert http_generate.generate_images(payload, trace=work) == []
    assert conversation.conversation_events is original
    usage.settle(account, lease, "no_image", work=work, exit_code=0)
    event, = usage.receipt(account)["recent_usage"]
    record = json.loads(caplog.records[-1].getMessage())
    assert event["charge"] == "unknown" and account["quota_remaining"] == 5
    assert event["code"] == "no_image"
    assert event["diagnostic"] == {k: record[k] for k in ("id", "stage", "code")}
    assert record["terminal_reason"] == expected
    assert record["upstream"]["saw_image_ref"] is seen_ref
    assert record["sub2api_request_id"] == REQUEST_ID
    assert event["sub2api_request_id"] == REQUEST_ID
    assert "private" not in caplog.text and "private" not in json.dumps(event)


def test_managed_worker_copies_correlation(monkeypatch):
    payload = ImageRequest(prompt="private prompt")
    payload._sub2api_request_id = REQUEST_ID
    managed = SimpleNamespace(purpose="generate")
    monkeypatch.setattr(http_dispatch.http_managed, "claim_generation", lambda *_: managed)
    monkeypatch.setattr(http_dispatch, "run_managed", lambda work, *_: work.sub2api_request_id)
    assert http_dispatch.run_image("legacy", payload) == REQUEST_ID


@pytest.mark.parametrize("route,reason,status,code,param", [
    ("generate", None, 502, "image_generation_failed", None),
    ("generate", "local_file_required", 422, "image_local_file_required", "prompt"),
    ("stream", "text_only_response", 502, "image_text_only", None),
    ("generate", "image_result_missing", 502, "image_result_missing", None),
    ("edit", "image_result_missing", 502, "image_result_missing", None),
    ("edit", "image_upstream_turn_error", 502, "image_upstream_turn_error", None),
    ("generate", "image_upstream_turn_error", 502, "image_upstream_turn_error", None),
    ("edit", "upstream_quota_exhausted", 502, "image_upstream_quota_exhausted", None),
    ("generate", "content_policy_violation", 400, "content_policy_violation", None),
    ("stream", "content_policy_violation", 400, "content_policy_violation", None),
    ("edit", "content_policy_violation", 400, "content_policy_violation", None),
])
def test_empty_worker_result_returns_safe_http_error(api, monkeypatch, caplog, request, route, reason, status, code, param):
    monkeypatch.setattr(http_dispatch.http_managed, "claim_generation", lambda *_: None)
    monkeypatch.setattr(http_dispatch, "claim_account", lambda *_, **_kw: "lease")
    monkeypatch.setattr(http_dispatch, "release_account", lambda *_: None)

    def run(_command, **options):
        assert options["env"]["CGIMG_SUB2API_REQUEST_ID"] == REQUEST_ID
        assert REQUEST_ID not in options["input"]
        worker = SimpleNamespace(purpose="generate", diagnostic_fd=options["pass_fds"][0])
        diag.capture(worker, None, stage="poll", code="no_image", terminal_reason=reason)
        return SimpleNamespace(returncode=0, stdout='{"data":[]}')

    monkeypatch.setattr(http_dispatch.subprocess, "run", run)
    dispatcher = http_dispatch.Dispatcher(load_accounts=lambda: accounts(1))
    request.addfinalizer(dispatcher.close)
    app, client = api
    app.state.generate = dispatcher.generate
    headers = {**HEADERS, REQUEST_ID_HEADER: REQUEST_ID}
    if route == "edit":
        response = edit(client, headers=headers, fields={"stream": "true"})
    else:
        response = client.post("/v2/images/generations", headers=headers,
                               json={"prompt": "private prompt", "stream": route == "stream"})
    assert response.status_code == status
    assert response.headers["content-type"] == "application/json"
    assert (response.json()["error"]["code"], response.json()["error"]["param"]) == (code, param)
    assert response.json()["error"]["type"] == ("server_error" if status >= 500 else "invalid_request_error")
    if reason == "content_policy_violation":
        assert response.json()["error"]["message"] == "The image request was blocked by upstream content policy."
    assert REQUEST_ID not in response.text and "private prompt" not in response.text
    record = json.loads(caplog.records[-1].getMessage())
    assert record["code"] == (code if reason else "no_image")
    assert record["sub2api_request_id"] == REQUEST_ID and record.get("terminal_reason") == reason


def test_observations_reset_between_legacy_conversations():
    def events(_backend, items):
        return iter(items)

    conversation = SimpleNamespace(conversation_events=events)
    work = SimpleNamespace(purpose="generate")
    with observe_conversation(conversation, work):
        list(conversation.conversation_events(object(), [{"blocked": True, "done": True}]))
        list(conversation.conversation_events(object(), [{"tool_invoked": False}]))
    assert work.upstream_evidence == {"saw_event": True, "saw_done": False, "moderation_blocked": False,
                                      "saw_conversation": False, "saw_image_ref": False, "tool_invoked": False}


def test_stream_error_fields_only_keep_recognized_upstream_details():
    from cgimg.http_image_evidence import safe_stream

    frames = [
        {"message": {"author": {"role": "user"}, "metadata": {"is_error": True, "error_code": "timeout"}}},
        {"type": "error", "error": {"code": "private-code", "type": "private-type", "message": "private body"}},
        {"type": "error", "code": "internal_error", "error_type": "server_error"},
        {"v": {"error": {"code": "upstream_error", "type": "private-type"}}},
    ]
    conversation = SimpleNamespace(conversation_events=lambda _: ({"raw": frame} for frame in frames))
    work = SimpleNamespace(purpose="generate")
    with observe_conversation(conversation, work):
        list(conversation.conversation_events(object()))
    evidence = safe_stream(work.upstream_evidence)
    assert evidence["stream_error"] is True
    assert evidence["stream_error_code"] == "internal_error"
    assert evidence["stream_error_type"] == "server_error"
    assert "private" not in json.dumps(evidence)
    assert safe_stream({"stream_error_code": "private-code", "stream_error_type": []}) == {}


@pytest.mark.parametrize("state", ["done", "eof", "deadline_eof", "hard_timeout", "read_error", "stopped"])
def test_stream_observations_distinguish_hard_timeout_and_last_event(monkeypatch, state):
    from cgimg import http_image_trace, http_upstream_transport
    from services.openai_backend_api import ImageStreamHardTimeoutError

    now = [50.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(http_image_trace, "time", clock)
    monkeypatch.setattr(http_upstream_transport, "time", clock)
    work = SimpleNamespace(purpose="generate")
    account_error = ConnectionError("private transport")

    def read(_response, _hard_cap_secs):
        now[0] += 1
        yield {"text": "private message"}
        now[0] += 2
        yield {"file_ids": ["fixture-image"]}
        now[0] += 6 if state == "eof" else 7
        if state == "hard_timeout":
            raise ImageStreamHardTimeoutError()
        if state == "read_error":
            raise account_error
        if state == "done":
            yield {"done": True}

    session = SimpleNamespace(request=None)
    backend = SimpleNamespace(session=session, _stream_picture_conversation=None, _iter_sse_payloads_capped=read)
    http_upstream_transport.install_hooks(backend, work)
    conversation = SimpleNamespace(conversation_events=lambda api: api._iter_sse_payloads_capped(None, 10))
    with observe_conversation(conversation, work):
        events = conversation.conversation_events(backend)
        if state == "stopped":
            next(events)
            next(events)
            events.close()
        elif state == "read_error":
            with pytest.raises(ConnectionError) as error:
                list(events)
            assert error.value is account_error
        elif state in ("hard_timeout", "deadline_eof"):
            with pytest.raises(ImageStreamHardTimeoutError):
                list(events)
        else:
            list(events)
    evidence = work.upstream_evidence
    assert evidence["stream_state"] == ("hard_timeout" if state == "deadline_eof" else state)
    assert evidence["stream_events"] == 2
    assert evidence["first_event_ms"] == 1_000
    assert evidence["last_event_ms"] == evidence["first_ref_ms"] == 3_000
    assert evidence["stream_elapsed_ms"] == {"stopped": 3_000, "eof": 9_000}.get(state, 10_000)
    assert evidence["stream_limit_ms"] == 10_000 and "private" not in json.dumps(evidence)


@pytest.mark.parametrize("raw_ids,output_id,outcome,expected", [
    (["stream-id"], "stream-id", "upscale_failed", ["debit", "process"]),
    (["stream-id"], "stream-id", "invalid_image", []),
    (["stream-id"], "stream-id", "lease_revoked", ["debit"]),
    ([], "stream-id", "upscale_failed", ["process"]),
    (["stream-id"], "recovered-id", "upscale_failed", ["process"]),
    (["stream-id", "second-id"], "second-id", "upscale_failed", ["process"]),
    (["stream-id"], "recovered-id", "success", ["process", "debit"]),
])
def test_source_debit_requires_structured_current_conversation(
    monkeypatch, raw_ids, output_id, outcome, expected,
):
    from cgimg import http_image_output, http_managed, http_upstream
    from cgimg.super_resolution import SuperResolutionError

    source = io.BytesIO()
    Image.new("RGB", (4, 4)).save(source, format="PNG")
    source_valid = outcome != "invalid_image"
    image_bytes = source.getvalue() if source_valid else b"incomplete image data"
    work = SimpleNamespace(purpose="generate")
    calls = []

    def debit(_):
        calls.append("debit")
        if outcome == "lease_revoked":
            raise LeaseBusy("revoked before accounting")

    monkeypatch.setattr(http_managed, "generated", debit)
    events = [{"conversation_id": "stream-id"}]
    events.extend({"raw": {"v": {"conversation_id": item}}} for item in raw_ids)
    monkeypatch.setattr(http_generate.conversation, "conversation_events", lambda *_: iter(events))

    def outputs(*_):
        list(http_generate.conversation.conversation_events(None))
        yield SimpleNamespace(kind="result", conversation_id=output_id,
                              data=[{"b64_json": base64.b64encode(image_bytes).decode()}])

    def process(image, *_):
        calls.append("process")
        if outcome == "upscale_failed":
            raise SuperResolutionError("test processing failure")
        return image

    monkeypatch.setattr(http_upstream, "outputs", outputs)
    monkeypatch.setattr(http_image_output, "_fit_static_image", process)
    payload = ImageRequest(prompt="draw")
    if outcome == "success":
        assert http_generate.generate_images(payload, work)
    else:
        failure = {"upscale_failed": SuperResolutionError, "invalid_image": http_generate.InvalidImageOutput,
                   "lease_revoked": LeaseBusy}[outcome]
        with pytest.raises(failure):
            http_generate.generate_images(payload, work)
        assert work.diagnostic_fault["code"] == outcome
    assert calls == expected
    assert work.upstream_evidence.get("source_validated", False) is source_valid
    assert work.upstream_evidence.get("source_correlated", False) is (expected[:1] == ["debit"])
    assert "stream-id" not in json.dumps(work.upstream_evidence)
