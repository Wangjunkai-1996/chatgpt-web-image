"""Run the real generation worker with a local upstream transport substitute."""
import base64
import json
import os
import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from cgimg import http_managed_usage
from cgimg import http_dispatch
from cgimg.http_accounts import ID_FIELD, _path
from cgimg.http_api import create_app
from cgimg.http_error_report import report
from cgimg.http_managed_schema import M
from cgimg.http_sqlite_generation import (
    GenerationAttempt, block_generation_submission, finish_generation, generation_status, pending_generations,
)
from cgimg.http_sqlite_ledger import SqliteLedger
from tests.test_http_api import HEADERS, KEY, post
from tests.test_http_image_output import image_bytes
from tests.test_http_sqlite_rollback import _publish_fixture_permit
from tests.test_http_sqlite_usage import scenario  # noqa: F401


LOCAL_UPSTREAM = """
import base64
import json
import os
from pathlib import Path
from types import SimpleNamespace

import cgimg._vendor_path
from cgimg.http_generate import checked_image
from cgimg import http_diagnostics as diag, http_generate, http_upstream
from cgimg.http_image_trace import ImageResultError
from cgimg.super_resolution import SuperResolutionError
from curl_cffi.requests import Session
from services.openai_backend_api import ImageStreamHardTimeoutError, OpenAIBackendAPI
from services.protocol import conversation

mode = os.environ['CGIMG_TEST_UPSTREAM']
if mode in ('busy-submit', 'busy-debit'):
    from cgimg import http_sqlite_worker
    from cgimg.http_sqlite_ledger import LedgerBusy

    def busy(*args, **kwargs):
        raise LedgerBusy('synthetic private storage detail')

    if mode == 'busy-submit':
        http_sqlite_worker.record_submit_intent = busy
    else:
        http_sqlite_worker.record_generation_debit = busy

submitted_user = {'id': '79426548-427d-42b7-9533-10da43efa958', 'author': {'role': 'user'}}

def local_request(self, method, url, **kwargs):
    if url == 'https://chatgpt.com/backend-api/files':
        assert method == 'POST'
        code = 'other' if mode == 'upload-untyped' else 'token_revoked'
        return SimpleNamespace(status_code=401, headers={}, text=json.dumps({'error': {'code': code}}))
    if url == 'https://auth.openai.com/oauth/token':
        assert method == 'POST' and kwargs['data']['refresh_token'] == 'synthetic-refresh'
        with Path(os.environ['CGIMG_TEST_REFRESHES']).open('a') as refreshes:
            refreshes.write('refresh\\n')
        if mode.endswith('timeout'):
            raise TimeoutError('local OAuth timeout')
        return SimpleNamespace(status_code=200, headers={}, text=json.dumps(
            {'access_token': 'synthetic-renewed', 'refresh_token': 'synthetic-renewed-refresh'}))
    if method == 'GET' and mode.startswith('refresh-'):
        assert kwargs['headers']['Authorization'] == 'Bearer synthetic-renewed'
        assert kwargs['allow_redirects'] is False
        if url == 'https://chatgpt.com/backend-api/me':
            identity = 'different-user' if mode.endswith('mismatch') else 'synthetic-id'
            body = {'id': identity, 'email': 'synthetic@example.test'}
        else:
            assert 'ordinary' not in mode
            assert url.startswith('https://chatgpt.com/backend-api/accounts/check/')
            if mode == 'refresh-plan-unavailable':
                return SimpleNamespace(status_code=503, text=json.dumps({
                    'error': {'message': 'private refresh response'}}))
            body = {'accounts': {'default': {'account': {'account_id': 'personal', 'plan_type': 'free'}}}}
        return SimpleNamespace(status_code=200, json=lambda: body)
    if method == 'GET' and (mode.startswith('stream-') or mode == 'upload-delayed'):
        assert 0 < kwargs['timeout'] <= 3
        headers = {key.lower(): value for key, value in kwargs['headers'].items()}
        if url == 'https://files.example.test/result':
            assert headers['authorization'] == ''
            return SimpleNamespace(status_code=200, content=base64.b64decode(os.environ['CGIMG_TEST_IMAGE']))
        token = 'synthetic-replacement' if mode == 'upload-delayed' else 'synthetic-access'
        assert headers['authorization'] == 'Bearer ' + token
        if url == 'https://chatgpt.com/backend-api/conversation/fixture/attachment/result/download':
            body = {'download_url': 'https://files.example.test/result'}
        else:
            assert url == 'https://chatgpt.com/backend-api/conversation/fixture'
            user_id = submitted_user['id']
            mapping = {user_id: {'message': submitted_user}}
            body = {'id': 'fixture', 'current_node': user_id, 'mapping': mapping}
            reads = Path(os.environ['CGIMG_TEST_SENDS']).with_name('reads')
            with reads.open('a') as log:
                log.write('read\\n')
            if mode == 'upload-delayed':
                body['current_node'] = 'waiting'
                mapping['waiting'] = {'parent': user_id, 'message': {
                    'author': {'role': 'assistant'}, 'channel': 'commentary',
                    'end_turn': False, 'status': 'finished_successfully'}}
            if mode == 'stream-recovered' or (mode.endswith('-delayed') and len(reads.read_text().splitlines()) == 3):
                body['current_node'] = 'output'
                mapping['output'] = {'parent': user_id, 'message': {
                    'author': {'role': 'tool', 'name': 'image_gen.text2im'}, 'status': 'finished_successfully',
                    'content': {'content_type': 'multimodal_text', 'parts': [
                        {'content_type': 'image_asset_pointer', 'asset_pointer': 'sediment://result'}]},
                }}
        return SimpleNamespace(status_code=200, headers={}, json=lambda: body)
    assert method == 'POST' and url == 'https://chatgpt.com/backend-api/f/conversation'
    with Path(os.environ['CGIMG_TEST_SENDS']).open('a') as sends:
        sends.write('send\\n')
    if mode == 'crash':
        os._exit(17)
    if mode == 'rejected':
        return SimpleNamespace(status_code=429, headers={}, close=lambda: None,
                               text=json.dumps({'error': {'code': 'quota_exhausted'}}))
    return SimpleNamespace(status_code=200, headers={})

def fail_after_validation(*args, **kwargs):
    checked_image(*args, **kwargs)
    raise SuperResolutionError('local fixture conversion failure')

def local_outputs(backend, request):
    assert backend.account['access_token'] in ('synthetic-access', 'synthetic-replacement', 'synthetic-renewed')
    if mode.startswith('upload-') and mode != 'upload-after-submit':
        if mode not in ('upload-replace', 'upload-delayed') or backend.account['access_token'] == 'synthetic-access':
            backend.session.request('POST', 'https://chatgpt.com/backend-api/files')
    if mode == 'edit' or mode.startswith('upload-'):
        assert len(request.images) == 1 and request.images[0].startswith('data:image/png;base64,')
    assert backend.find_conversation_by_prompt('fixture', 0) == ''
    list(conversation.conversation_events(backend, request))
    if mode == 'turn-error':
        backend._poll_image_results('fixture')
    yield SimpleNamespace(kind='result', text=None, conversation_id='fixture', data=[
        {'b64_json': os.environ['CGIMG_TEST_IMAGE']},
    ])

def local_events(backend, request):
    trace = 'private-invalid-trace' if mode == 'rejected' else os.environ['CGIMG_TEST_SUBMIT_TRACE'].upper()
    backend.session.request('POST', 'https://chatgpt.com/backend-api/f/conversation',
                            headers={'X-Oai-Turn-Trace-Id': trace}, json={'messages': [submitted_user]})
    if mode == 'upload-after-submit':
        backend.session.request('POST', 'https://chatgpt.com/backend-api/files')
    yield {'raw': {'conversation_id': 'other' if mode == 'unbound' else 'fixture'}}
    if mode == 'turn-error':
        error = {'code': 'internal_error', 'type': 'server_error', 'message': 'private-stream-body'}
        message = {'author': {'role': 'assistant'}, 'metadata': {'is_error': True, 'error': error}}
        yield {'raw': {'conversation_id': 'fixture', 'v': {'message': message}}}
    if mode.startswith('stream-') or mode == 'upload-delayed':
        raise ImageStreamHardTimeoutError('fixture stream timeout')

if mode == 'local-failure':
    http_generate.checked_image = fail_after_validation

if mode == 'turn-error':
    original_backend = http_upstream._new_backend

    def backend_with_failed_poll(token, work):
        backend = original_backend(token, work)

        def failed_poll(_conversation_id, *_args, **_kwargs):
            diag.enter(work, 'poll')
            work.poll_evidence = {'reads': 2, 'matched_reads': 2, 'turn_check': 'confirmed',
                                  'turn_code': 'internal_server_error', 'notice_hint': 'busy'}
            diag.checkpoint_poll(work)
            raise ImageResultError('image_upstream_turn_error')

        backend._poll_image_results = failed_poll
        return backend

    http_upstream._new_backend = backend_with_failed_poll

if mode in ('zero', 'replacement'):
    OpenAIBackendAPI._get_me = lambda self: {'id': 'synthetic-id', 'email': 'synthetic@example.test'}
    OpenAIBackendAPI._get_default_account = lambda self: {'account_id': 'personal', 'plan_type': 'free'}
    OpenAIBackendAPI._get_conversation_init = lambda self: {
        'limits_progress': [{'feature_name': 'image_gen', 'remaining': 0, 'total': 5}]
    }

Session.request = local_request
conversation.stream_image_outputs = local_outputs
conversation.conversation_events = local_events
"""


@pytest.mark.parametrize(("mode", "outcome", "sends", "delivery", "status"), [
    ("delivered", "used", 1, True, 200),
    ("edit", "used", 1, True, 200),
    ("local-failure", "used", 1, False, 503),
    ("rejected", "rejected", 1, False, 502),
    ("zero", "not_sent", 0, False, 502),
    ("blocked-write", "not_sent", 0, False, 503),
    ("busy-submit", "not_sent", 0, False, 429),
    ("busy-debit", None, 1, None, 503),
    ("busy-settle", None, 1, None, 503),
    ("crash", None, 1, None, 502),
    ("turn-error", None, 1, None, 502),
    ("stream-recovered", "used", 1, True, 200),
    ("stream-delayed", "used", 1, True, 200),
    ("upload-replace", "not_sent", 1, False, 200),
    ("upload-delayed", "not_sent", 1, False, 200),
    ("upload-twice", "not_sent", 0, False, 502),
    ("upload-untyped", "not_sent", 0, False, 502),
    ("upload-after-submit", None, 1, None, 502),
    ("upload-rollback", None, 0, None, 503),
    ("stream-no-output", None, 1, None, 502),
    ("unbound", None, 1, None, 502),
    ("revoked", "used", 1, False, 502),
    ("replacement", "not_sent", 1, False, 200),
    ("refresh-success", "used", 1, True, 200),
    ("refresh-timeout", None, 0, None, 502),
    ("refresh-mismatch", None, 0, None, 502),
    ("refresh-plan-unavailable", None, 0, None, 502),
    ("refresh-ordinary-success", "used", 1, True, 200),
    ("refresh-ordinary-mismatch", None, 0, None, 502),
])
def test_real_worker_settles_only_with_durable_evidence(scenario, tmp_path, monkeypatch,
                                                       mode, outcome, sends, delivery, status):
    isolated, row, _ = scenario
    if "ordinary" in mode:
        row = {ID_FIELD: row[ID_FIELD], "user_id": row[M]["web_user_id"], "email": row[M]["email"],
               "refresh_token": row["refresh_token"], "last_quota": 4, "refresh_error_at": 100}
    if mode.startswith("refresh-"):
        claims = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + 600}).encode()).decode().rstrip("=")
        row["access_token"] = f"fixture.{claims}.sig"
    original_token = row["access_token"]
    if mode in ("zero", "replacement"):
        row[M]["quota_remaining"] = 1
    isolated.insert_account(row)
    if mode == "replacement":
        isolated.insert_account({ID_FIELD: "second", "access_token": "synthetic-replacement"})
    if mode.startswith("upload-"):
        second = {ID_FIELD: "second", "access_token": "synthetic-replacement", "refresh_token": "new-refresh",
                  M: dict(row[M], account_id=8, web_user_id="second", email="second@example.test",
                          operation_id=str(uuid4()))}
        isolated.insert_account(second)
        if mode == "upload-twice":
            isolated.insert_account({ID_FIELD: "third", "access_token": "unused"})
        if mode == "upload-rollback":
            with isolated._transaction(write=True) as db:
                db.execute("""
                    CREATE TRIGGER fail_close BEFORE UPDATE OF outcome ON generation_attempts
                    BEGIN SELECT RAISE(ABORT, 'synthetic settlement failure'); END
                """)
    if mode == "blocked-write":
        with isolated._transaction(write=True) as db:
            db.execute("""
                CREATE TRIGGER fail_submit BEFORE UPDATE OF submit_intent_at ON generation_attempts
                BEGIN SELECT RAISE(ABORT, 'local fixture write failure'); END
            """)
    permit = tmp_path / "release" / "state.json"
    permit.parent.mkdir(mode=0o700)
    ledger = SqliteLedger.open_guarded(isolated.path.parent, isolated.identity, permit)
    gate = ledger._write_gate
    gate.lock_path.touch(mode=0o600)
    gate.instance_path.touch(mode=0o600)
    _publish_fixture_permit(gate, "running", "fixture-guarded")

    (tmp_path / "sitecustomize.py").write_text(LOCAL_UPSTREAM)
    parent_pythonpath = os.environ.get("PYTHONPATH")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [str(tmp_path), parent_pythonpath])))
    monkeypatch.setenv("CGIMG_TEST_UPSTREAM", mode)
    submit_trace = str(uuid4())
    monkeypatch.setenv("CGIMG_TEST_SUBMIT_TRACE", submit_trace)
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_BACKEND", "json")
    events = tmp_path / "events"
    monkeypatch.setenv("CGIMG_IMAGE_EVENT_LOG_DIR", str(events))
    send_log = tmp_path / "sends"
    refresh_log = tmp_path / "refreshes"
    monkeypatch.setenv("CGIMG_TEST_SENDS", str(send_log))
    monkeypatch.setenv("CGIMG_TEST_REFRESHES", str(refresh_log))
    image = base64.b64encode(image_bytes()).decode("ascii")
    monkeypatch.setenv("CGIMG_TEST_IMAGE", image)
    json_before = _path().read_bytes()
    if mode == "busy-settle":
        def busy(*args, **kwargs):
            raise http_dispatch.LedgerBusy("synthetic private storage detail")

        monkeypatch.setattr(http_dispatch, "finish_generation", busy)
    if mode == "revoked":
        settle = http_dispatch.finish_generation

        def revoke_at_settlement(ledger, attempt, *args, **kwargs):
            if kwargs.get("delivered"):
                assert block_generation_submission(ledger, attempt)
            return settle(ledger, attempt, *args, **kwargs)

        monkeypatch.setattr(http_dispatch, "finish_generation", revoke_at_settlement)

    correlation = str(uuid4())
    with TestClient(create_app(KEY, sqlite_writer=ledger)) as client:
        client.headers['X-KKai-Image-Request-Id'] = correlation
        ready = client.get("/readyz", headers=HEADERS)
        count = 1 + (mode == "replacement" or mode.startswith("upload-")) + (mode == "upload-twice")
        assert ready.status_code == 200 and ready.json()["accounts"] == count
        response = (client.post('/v2/images/edits', headers=HEADERS,
                                data={'model': 'gpt-image-2', 'prompt': 'Make the image red'},
                                files={'image': ('reference.png', image_bytes(), 'image/png')})
                    if mode in ('edit', 'turn-error') or mode.startswith("upload-") else post(client))
    if mode in ("revoked", "busy-settle"):
        assert ledger.settlements.counts() == ((0, 0) if mode == "revoked" else (1, 1))
    assert response.status_code == status, response.text
    if mode.startswith("busy-"):
        assert response.headers.get("Retry-After") == ("10" if not sends else None)
        assert response.json()["error"]["code"] == ("account_store_unavailable" if sends else "server_busy")
        assert "private storage detail" not in response.text
        if mode == "busy-settle":
            rows = [json.loads(line) for line in (events / "errors.jsonl").read_text().splitlines()]
            timing, = [r for r in rows if r["event"] == "image_worker_timing"]
            assert timing["outcome"] == "settlement_failed"
            assert any(r.get("code") == "settlement_failed" and r.get("exception") == "LedgerBusy" for r in rows)
    assert submit_trace not in response.text
    if delivery or mode == "replacement":
        assert response.json()["data"][0]["b64_json"] == image
    if mode in ("rejected", "zero"):
        assert response.json()["error"]["code"] == "image_upstream_quota_exhausted"
    if mode == "blocked-write":
        assert response.json()["error"]["code"] == "account_store_unavailable"
        case_id, = report(events, gateway_id=correlation)["case_ids"]
        failure, = report(events, case_id=case_id)["diagnosis"]["failures"]
        assert failure["exception"] == "LedgerUnavailable"
        assert failure["location"][0] == "http_sqlite_ledger.py"
    if mode == "turn-error":
        assert response.json()["error"]["code"] == "image_upstream_turn_error"
        case_id, = report(events, gateway_id=correlation)["case_ids"]
        case = report(events, case_id=case_id)
        failure, = case["diagnosis"]["failures"]
        assert failure["stage"] == "poll" and failure["code"] == "image_upstream_turn_error"
        assert failure["exit_code"] == 0
        assert failure["poll"]["turn_check"] == "confirmed"
        assert failure["poll"]["turn_code"] == "internal_server_error"
        assert failure["upstream"]["submit_trace_id"] == submit_trace
        assert failure["upstream"]["stream_error_code"] == "internal_error"
        assert failure["upstream"]["stream_error_type"] == "server_error"
        assert "internal_server_error" in case["diagnosis"]["conclusion"]
        archive = (events / "errors.jsonl").read_text()
        assert "synthetic-access" not in archive
        assert "Make the image red" not in archive
        assert "private-stream-body" not in archive
    if mode == "crash":
        case_id, = report(events, gateway_id=correlation)["case_ids"]
        failure, = report(events, case_id=case_id)["diagnosis"]["failures"]
        assert failure["upstream"]["submit_trace_id"] == submit_trace
    if mode.startswith("stream-"):
        case_id, = report(events, gateway_id=correlation)["case_ids"]
        diagnosis = report(events, case_id=case_id)["diagnosis"]
        retry, = diagnosis["poll_retries"]
        assert (retry["stage"], retry["code"]) == ("stream", "upstream_timeout")
        reads = (tmp_path / "reads").read_text().splitlines()
        assert reads == ["read"] * (1 if mode == "stream-recovered" else 3)
        assert retry["poll"]["reads"] == len(reads)
        if mode in ("stream-recovered", "stream-delayed"):
            assert retry["poll"]["recovery"] == "recovered"
            assert diagnosis["outcome"] == "recovered" and diagnosis["failures"] == []
        else:
            failure, = diagnosis["failures"]
            assert failure["exception"] == "ImageStreamHardTimeoutError"
            assert failure["poll"]["recovery"] == "no_output"
    if mode == "rejected":
        case_id, = report(events, gateway_id=correlation)["case_ids"]
        failure, = report(events, case_id=case_id)["diagnosis"]["failures"]
        assert failure["rejected_at_submission"] and failure["http_status"] == 429
        assert "submit_trace_id" not in failure.get("upstream", {})
        assert "private-invalid-trace" not in (events / "errors.jsonl").read_text()
    refresh_proof_failures = {
        "refresh-mismatch": ("identity", "identity_mismatch", None),
        "refresh-ordinary-mismatch": ("identity", "identity_mismatch", None),
        "refresh-plan-unavailable": ("plan", "upstream_5xx", 503),
    }
    if mode in refresh_proof_failures:
        case_id, = report(events, gateway_id=correlation)["case_ids"]
        failure, = report(events, case_id=case_id)["diagnosis"]["failures"]
        assert (failure["stage"], failure["code"], failure.get("http_status")) == refresh_proof_failures[mode]
        archive = (events / "errors.jsonl").read_text()
        assert "private refresh response" not in archive and "different-user" not in archive
    if mode == "delivered":
        assert report(events)["archive"]["files"] == 0
    assert (send_log.read_text().splitlines() if send_log.exists() else []) == ["send"] * sends
    assert (refresh_log.read_text().splitlines() if refresh_log.exists() else []) == (
        ["refresh"] if mode.startswith("refresh-") else [])
    assert _path().read_bytes() == json_before

    with ledger._transaction() as db:
        keys = db.execute("SELECT id, account_id, lease_id FROM generation_attempts ORDER BY claimed_at").fetchall()
    if mode.startswith("upload-"):
        attempts = [generation_status(ledger, GenerationAttempt(*key)) for key in keys]
        replaced = mode in ("upload-replace", "upload-delayed")
        if mode == "upload-delayed":
            from datetime import datetime, UTC
            from cgimg.http_daily_report import report as daily_report

            assert (tmp_path / "reads").read_text().splitlines() == ["read"] * 3
            daily = daily_report(events, end=datetime.now(UTC))
            assert daily["overall"]["complete"] == 1
            assert daily["reselection"]["auth_invalid"] == daily["reselection"]["retry_successes"] == 1
            assert daily["stream_recovery"] == {"success": 1, "success_rate": 1.0}
            assert daily["worker_failures"] == {"token_revoked": 1}
        assert len(keys) == (2 if replaced or mode == "upload-twice" else 1)
        assert sum(a.submit_intent_at is not None for a in attempts) == sends
        assert sum(a.confirmed_debit_at is not None for a in attempts) == int(replaced)
        assert attempts[0].outcome == outcome
        first = ledger.get_account(row[ID_FIELD])[M]
        other = ledger.get_account("second")[M]
        assert first["quota_remaining"] == 3 and other["quota_remaining"] == 3 - int(replaced)
        if replaced or mode == "upload-twice":
            assert first["state"] == "reauth_required" and first["observation"]["code"] == "token_revoked"
            assert not pending_generations(ledger)
            assert keys[1][1] == "second"
            if replaced:
                assert attempts[1].delivered and response.json()["data"][0]["b64_json"] == image
                assert finish_generation(ledger, GenerationAttempt(*keys[1]), "used", worker_exited=True, delivered=True)
                assert ledger.get_account("second")[M] == other
                assert other["successful_images_total"] == 71
            else:
                assert attempts[1].outcome == "not_sent" and other["state"] == "reauth_required"
        elif mode == "upload-after-submit":
            assert attempts[0].closed_unknown_at and first["usage_balance_uncertain"]
        else:
            assert first["state"] == "ready"
        return
    if mode == "replacement":
        first, second = map(lambda key: GenerationAttempt(*key), keys)
        denied = generation_status(ledger, first)
        delivered = generation_status(ledger, second)
        assert denied.submit_intent_at is None and denied.outcome == "not_sent"
        assert second.account_id == "second" and delivered.outcome == "used" and delivered.delivered
        assert not pending_generations(ledger)
        return
    key, = keys
    attempt = GenerationAttempt(*key)
    recorded = generation_status(ledger, attempt)
    assert (recorded.submit_intent_at is not None) == bool(sends)
    assert recorded.outcome == outcome
    assert recorded.delivered is delivery
    closed_unknown = outcome is None and sends > 0 and mode != "busy-settle"
    assert (recorded.closed_unknown_at is not None) == closed_unknown
    assert pending_generations(ledger) == ([attempt] if outcome is None and not closed_unknown else [])
    stored = ledger.get_account(row[ID_FIELD])
    refreshed = mode.startswith("refresh-") and mode.endswith("-success")
    assert stored["access_token"] == ("synthetic-renewed" if refreshed else original_token)
    assert recorded.refresh_pending == (mode.startswith("refresh-") and not refreshed)
    assert (recorded.confirmed_debit_at is not None) == (outcome == "used" or mode == "busy-settle")
    if "ordinary" in mode:
        expected = {**row, "access_token": "synthetic-renewed", "refresh_token": "synthetic-renewed-refresh",
                    "saved_at": stored["saved_at"], "refresh_error_at": None} if refreshed else row
        assert stored == expected
        return
    account = stored[M]
    if closed_unknown:
        assert account["usage_balance_uncertain"]
        event, = http_managed_usage.receipt(account)["recent_usage"]
        assert (event["outcome"], event["charge"]) == ("failure", "unknown")
    if outcome in ('used', 'rejected'):
        usage_before = http_managed_usage.receipt(account)
        event, = usage_before['recent_usage']
        assert event['sub2api_request_id'] == correlation
        assert finish_generation(ledger, attempt, outcome, worker_exited=True, delivered=delivery,
                                 failure_code=recorded.failure_code)
        assert http_managed_usage.receipt(ledger.get_account(row[ID_FIELD])[M]) == usage_before
    assert account["quota_remaining"] == (2 if recorded.confirmed_debit_at is not None
                                          else 0 if mode in ("rejected", "zero") else 3)
    assert account["successful_images_total"] == (71 if delivery else 70)
    if mode == "local-failure":
        assert recorded.failure_code == "upscale_failed"
        event, = http_managed_usage.receipt(account)["recent_usage"]
        assert event["charge"] == "used"
    if mode == "revoked":
        assert recorded.failure_code == "lease_revoked"
