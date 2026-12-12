"""Exercise persistent private receipts through the generation and edit routes."""
from concurrent.futures import ThreadPoolExecutor
import base64
from io import BytesIO
import json
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from cgimg import http_image_attempts as attempts
from cgimg.http_api import create_app
from cgimg.http_capacity import NoAccountsConfigured
from cgimg.http_image_trace import ImageResultError
from tests.test_http_api import HEADERS, IMAGE, KEY
from tests.test_http_edits import picture
from tests.test_http_web_models import backend, generation_work  # noqa: F401


@pytest.fixture(autouse=True)
def account_directory(monkeypatch, tmp_path):
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_DIR", str(tmp_path))


def app_with(generate):
    app = create_app(KEY)
    app.state.accounts = lambda: ["test-account"]
    app.state.generate = generate
    return app


def target():
    identifier = str(uuid4())
    return f"/v1/images/attempts/{identifier}", {**HEADERS, attempts.HEADER: identifier}


def generate(client, headers, **fields):
    return client.post("/v1/images/generations", headers=headers, json={"prompt": "private prompt", **fields})


def status(client, path):
    response = client.get(path, headers=HEADERS)
    assert response.headers[attempts.PROTOCOL] == "1"
    assert response.headers["Cache-Control"] == "no-store"
    return response


def test_single_dispatch_ready_replays_after_app_restart():
    path, headers = target()
    entered, release = Event(), Event()

    def one_call(payload):
        entered.set()
        assert release.wait(5)
        return [dict(IMAGE)]

    with TestClient(app_with(one_call)) as client, ThreadPoolExecutor(1) as pool:
        assert status(client, path).status_code == 404
        assert client.get(path).status_code == 401
        original = pool.submit(generate, client, headers)
        try:
            assert entered.wait(5)
            assert status(client, path).json() == {"state": "pending", "data": []}
            duplicate = generate(client, headers)
            assert duplicate.status_code == 409
            assert duplicate.headers[attempts.PROTOCOL] == "1"
            assert generate(client, headers, prompt="different").json()["error"]["code"] == "image_attempt_conflict"
        finally:
            release.set()
        response = original.result(5)
        assert response.status_code == 200 and response.json()["data"] == [IMAGE]

    with TestClient(app_with(lambda _: pytest.fail("duplicate dispatch"))) as client:
        assert status(client, path).json() == {"state": "ready", "data": [IMAGE]}
        assert generate(client, headers).json()["data"] == [IMAGE]


@pytest.mark.parametrize("error,state", [
    (NoAccountsConfigured(), "unsubmitted"),
    (ImageResultError("text_only_response"), "failed"),
    (ImageResultError("result_poll_timeout"), "pending"),
    (RuntimeError("private upstream payload"), "pending"),
])
def test_only_known_terminal_attempts_get_terminal_receipts(error, state):
    path, headers = target()
    seen = []

    def fail(payload):
        seen.append(payload)
        raise error

    with TestClient(app_with(fail)) as client:
        assert generate(client, headers).status_code in (502, 503)
        assert status(client, path).json() == {"state": state, "data": []}
        assert generate(client, headers).status_code == 409
    assert len(seen) == 1


def test_edit_attempt_tracks_uploaded_reference():
    path, headers = target()
    seen = []
    with TestClient(app_with(lambda payload: seen.append(payload) or [IMAGE])) as client:
        def edit(reference):
            return client.post("/v1/images/edits", headers=headers, data={"prompt": "reference"},
                               files={"image": ("reference.png", reference, "image/png")})

        assert edit(picture()).status_code == 200
        assert edit(picture()).status_code == 200
        assert edit(picture(color="blue")).status_code == 409
        assert generate(client, headers).status_code == 409
        assert status(client, path).json() == {"state": "ready", "data": [IMAGE]}
    assert len(seen) == 1 and len(seen[0].reference_images) == 1
    assert seen[0]._attempt_recovery is None


@pytest.mark.parametrize("size,upscale,expected", [
    ("2048x2048", None, (2048, 2048)),
    ("2048x2049", None, None),
    ("2048x2049", False, (2048, 2049)),
    ("1024x1024", True, None),
])
def test_generation_recovery_only_keeps_sizes_without_ai_upscale(size, upscale, expected):
    _, headers = target()
    bindings = []
    with TestClient(app_with(lambda payload: bindings.append(payload._attempt_recovery) or [IMAGE])) as client:
        assert generate(client, headers, size=size, upscale=upscale).status_code == 200
    binding, = bindings
    if expected is None:
        assert binding is None
    else:
        assert binding[3] == expected


def test_invalid_ids_and_multi_image_attempts_do_not_dispatch():
    path, headers = target()
    with TestClient(app_with(lambda _: pytest.fail("invalid attempt dispatched"))) as client:
        assert generate(client, {**headers, attempts.HEADER: "../auth.json"}).status_code == 400
        assert generate(client, {**headers, attempts.HEADER: headers[attempts.HEADER].upper()}).status_code == 400
        assert generate(client, headers, n=2).status_code == 400
        assert status(client, path).status_code == 404


def test_expires_ready_bytes_and_preserves_interrupted_attempt_through_budget(monkeypatch):
    now = [100]
    monkeypatch.setattr(attempts, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setenv("CGIMG_IMAGE_ATTEMPT_RETENTION_SECS", "10")
    finished, interrupted = str(uuid4()), str(uuid4())
    token, _ = attempts.claim(finished, "digest", 60)
    attempts.claim(interrupted, "digest", 60)
    attempts.finish(finished, token, "ready", [IMAGE])
    now[0] = 111
    attempts.prune()
    assert attempts.lookup(finished) is None
    assert attempts.claim(interrupted, "digest", 60) == (None, {"state": "pending", "data": []})
    now[0] = 171
    attempts.prune()
    assert attempts.lookup(interrupted) is None


def test_failed_ready_commit_returns_error_without_redispatch(monkeypatch):
    path, headers = target()
    seen = []

    def fail_finish(*_):
        raise attempts.Unavailable()

    monkeypatch.setattr(attempts, "finish", fail_finish)
    with TestClient(app_with(lambda payload: seen.append(payload) or [IMAGE])) as client:
        assert generate(client, headers).status_code == 503
        assert status(client, path).json() == {"state": "pending", "data": []}
        assert generate(client, headers).status_code == 409
    assert len(seen) == 1


def test_storage_capacity_refuses_new_attempt_before_dispatch(monkeypatch):
    monkeypatch.setattr(attempts, "_MAX_ROWS", 1)
    first_path, first_headers = target()
    second_path, second_headers = target()
    seen = []
    with TestClient(app_with(lambda payload: seen.append(payload) or [IMAGE])) as client:
        assert generate(client, first_headers).status_code == 200
        assert generate(client, second_headers).status_code == 503
        assert status(client, second_path).status_code == 404
        assert status(client, first_path).json() == {"state": "ready", "data": [IMAGE]}
    assert len(seen) == 1


@pytest.mark.parametrize("binding_changed,asset_case,explicit_size", [
    (None, "original", False), (None, "original", True),
    ("before_lookup", "original", False), ("during_download", "original", False),
    (None, "mixed_tools", False), (None, "unrelated_tool", False), (None, "multiple_image_results", False),
])
def test_late_lookup_uses_only_the_original_managed_turn(
    tmp_path, monkeypatch, backend, binding_changed, asset_case, explicit_size,
):
    from cgimg import http_managed as managed, http_managed_usage as usage
    from cgimg.http_attempt_recovery import checkpoint, worker_binding
    from services import openai_backend_api as vendor

    work = generation_work(tmp_path, monkeypatch)
    work.stream_conversation_id = "original-conversation"
    work.submitted_message_id = str(uuid4())
    managed.mark_submit(work)
    path, headers = target()

    def lose_result(payload):
        checkpoint(work, worker_binding(json.dumps(payload._attempt_recovery)))
        usage.finish(work, "worker_failed", exit_code=1)
        raise ImageResultError("result_poll_timeout")

    fields = {"size": "1024x1024", "stream": True} if explicit_size else {}
    with TestClient(app_with(lose_result)) as client:
        assert generate(client, headers, **fields).status_code == 502
    if binding_changed == "before_lookup":
        managed.rotate(work, {"access_token": "new-access"})

    user = work.submitted_message_id
    document = {"conversation_id": work.stream_conversation_id, "current_node": "tool", "mapping": {
        user: {"message": {"author": {"role": "user"}}},
        "tool": {"parent": user, "message": {"author": {"role": "tool", "name": "image_gen"},
                 "status": "finished_successfully", "content": {"content_type": "multimodal_text", "parts": [
                     {"content_type": "image_asset_pointer", "asset_pointer": "sediment://late-image"},
                 ]}}},
    }}
    if asset_case in ("mixed_tools", "unrelated_tool", "multiple_image_results"):
        other_tool_name = "image_gen" if asset_case == "multiple_image_results" else "other_tool"
        document["mapping"]["other"] = {"parent": "tool", "message": {
            "author": {"role": "tool", "name": other_tool_name}, "status": "finished_successfully",
            "content": {"content_type": "multimodal_text", "parts": [
                {"content_type": "image_asset_pointer", "asset_pointer": "file-service://unexpected"},
            ]},
        }}
        document["current_node"] = "other"
        if asset_case == "unrelated_tool":
            document["mapping"]["tool"]["message"]["author"].pop("name")
    urls = [
        "https://chatgpt.com/backend-api/conversation/original-conversation",
        "https://chatgpt.com/backend-api/conversation/original-conversation/attachment/late-image/download",
        "https://files.oaiusercontent.com/late-image?private-signature",
    ]
    requested = []
    raw = picture()

    def request(method, url, **options):
        assert method == "GET" and options["allow_redirects"] is False
        assert 0 < options["timeout"] <= 3
        index = len(requested)
        requested.append(url)
        assert url == urls[index]
        if index == 0:
            return SimpleNamespace(status_code=200, json=lambda: document)
        if index == 1:
            return SimpleNamespace(status_code=200, json=lambda: {"download_url": urls[2]})
        assert options["headers"]["Authorization"] == ""
        if binding_changed == "during_download":
            managed.rotate(work, {"access_token": "new-access"})
        return SimpleNamespace(status_code=200, headers={}, iter_content=lambda: iter((raw,)), close=lambda: None)

    backend.session.request = request
    backend.session.get = lambda url, **options: backend.session.request("GET", url, **options)
    backend.session.curl_options = {}
    monkeypatch.setattr(vendor, "OpenAIBackendAPI", lambda **_: backend)
    ambiguous = asset_case in ("unrelated_tool", "multiple_image_results")
    with TestClient(app_with(lambda _: pytest.fail("late lookup generated again"))) as client:
        result = status(client, path).json()
        assert result["state"] == ("pending" if binding_changed or ambiguous else "ready")
        if not binding_changed and not ambiguous:
            item, = result["data"]
            image = base64.b64decode(item["b64_json"])
            if explicit_size:
                assert item["size"] == "1024x1024"
                with Image.open(BytesIO(image)) as output:
                    assert output.size == (1024, 1024)
            else:
                assert image == raw
    expected_urls = [] if binding_changed == "before_lookup" else urls[:1] if ambiguous else urls
    assert requested == expected_urls
    event, = managed.query("model-test", 1)["row"]["recent_usage"]
    assert event["charge"] == "unknown"


@pytest.mark.parametrize("conflicting_ids", [False, True])
def test_checkpoint_requires_unambiguous_structured_stream_id(tmp_path, monkeypatch, conflicting_ids):
    from cgimg.http_image_trace import observe_conversation
    from cgimg import http_managed as managed

    work = generation_work(tmp_path, monkeypatch)
    managed.mark_submit(work)
    work.submitted_message_id = str(uuid4())
    identifier = str(uuid4())
    token, _ = attempts.claim(identifier, "fingerprint", 30)
    work.image_attempt_binding = (identifier, token, False, None)
    events = [{"raw": {"conversation_id": "original-conversation"}, "tool_invoked": True}]
    if conflicting_ids:
        events.append({"raw": {"conversation_id": "another-conversation"}})
    events.append({"done": True})
    conversation = SimpleNamespace(conversation_events=lambda _: iter(events))
    with observe_conversation(conversation, work):
        assert list(conversation.conversation_events(None)) == events
    attempts.finish(identifier, token, "pending")
    recheck = attempts.claim_recheck(identifier)
    if conflicting_ids:
        assert recheck is None
    else:
        assert recheck[1]["conversation"] == "original-conversation"
        assert recheck[1]["message"] == work.submitted_message_id
