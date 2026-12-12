"""Preserve trusted account evidence when rejected-stream cleanup fails."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from types import SimpleNamespace

from curl_cffi import requests
import pytest

from cgimg import http_managed as managed
from cgimg.http_upstream_transport import _error_code, _explicit_quota_rejection, _rejected_submit_json, install_hooks


@pytest.mark.parametrize("payload", [
    {"error": "quota_exhausted"},
    {"type": "error", "code": "quota_exhausted"},
    {"error": {"code": "quota_exhausted"}, "task_id": "synthetic"},
    {"error": {"code": "quota_exhausted", "accepted": True}},
    {"error": {"code": "quota_exhausted", "type": "content_policy_error"}},
    {"error": {"code": "quota_exhausted", "param": "prompt"}},
])
def test_ambiguous_envelopes_do_not_prove_quota_rejection(payload):
    assert not _explicit_quota_rejection(payload)


@pytest.mark.parametrize("method,path,status,code,kind,endpoint", [
    ("POST", "/backend-api/f/conversation", 401, None, "auth_invalid", "web_generation"),
    ("POST", "/backend-api/f/conversation", 429, "quota_exhausted", "rate_limit", "web_generation"),
    ("GET", "/backend-api/me", 403, "account_deactivated", "official_terminal", "web_me"),
])
@pytest.mark.parametrize("close_fails", [False, True])
@pytest.mark.parametrize("report_fails", [False, True])
def test_rejected_stream_preserves_issue_and_attempts_cleanup(
        monkeypatch, method, path, status, code, kind, endpoint, close_fails, report_fails):
    work = object()
    events, issues = [], []

    def close():
        events.append("close")
        if close_fails:
            raise OSError("synthetic cleanup failure")

    response = SimpleNamespace(status_code=status, headers={"Retry-After": "90"},
        text=json.dumps({"error": {"code": code}}) if code else "{}", close=close)

    def request(*_args, **_kwargs):
        events.append("request")
        return response

    def snapshot(actual):
        assert actual is work
        events.append("snapshot")

    def submit(actual):
        assert actual is work
        events.append("submit")

    def report(actual, issue, *, rejected_submit=False):
        assert actual is work
        assert rejected_submit is (status == 429)
        assert events[-1] == ("request" if rejected_submit else "close")
        events.append("report")
        issues.append(issue)
        if report_fails:
            raise RuntimeError("synthetic persistence failure")

    monkeypatch.setattr(managed, "snapshot", snapshot)
    monkeypatch.setattr(managed, "mark_submit", submit)
    monkeypatch.setattr(managed, "record_issue", report)
    session = SimpleNamespace(request=request, headers={"Authorization": "Bearer synthetic-access"})
    backend = SimpleNamespace(session=session, access_token="synthetic-access",
                              _stream_picture_conversation=lambda *_args: iter(()))
    install_hooks(backend, work)

    error = RuntimeError if report_fails else managed.UpstreamIssue
    with pytest.raises(error) as caught:
        session.request(method, "https://chatgpt.com" + path, stream=True)

    assert len(issues) == 1
    assert (issues[0].kind, issues[0].endpoint, issues[0].status) == (kind, endpoint, status)
    assert issues[0].personal is (kind == "official_terminal")
    if kind == "rate_limit":
        assert issues[0].delay == 90
    if report_fails:
        assert str(caught.value) == "synthetic persistence failure"
    else:
        assert caught.value is issues[0]
        with pytest.raises(RuntimeError, match="Managed upstream request stopped"):
            session.request("GET", "https://chatgpt.com/backend-api/me")
    cleanup = ["report", "close"] if status == 429 else ["close", "report"]
    assert events == ["snapshot", *(["submit"] if method == "POST" else []), "request", *cleanup]


def test_real_streamed_rejection_checks_deadline_and_complete_body():
    delayed = Event()
    payload = b'{"error":{"code":"quota_exhausted"}}'

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = {
                "/oversize": b" " * 65537,
                "/duplicate": b'{"error":{"code":"other","code":"quota_exhausted"}}',
                "/nested": b'{"error":' + b"[" * 1500 + b"0" + b"]" * 1500 + b"}",
            }.get(self.path, payload)
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body) + (32 if self.path == "/truncated" else 0)))
            self.end_headers()
            if self.path == "/slow":
                self.wfile.write(body[:5])
                self.wfile.flush()
                delayed.wait(2)
                self.wfile.write(body[5:])
            else:
                self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            with requests.Session(trust_env=False) as session:
                base = f"http://127.0.0.1:{server.server_port}"
                with session.stream("POST", base + "/full", timeout=2) as response:
                    assert response.text == ""
                    assert _rejected_submit_json(response, object()) == json.loads(payload)
                for path in ("/oversize", "/duplicate", "/truncated"):
                    with session.stream("POST", base + path, timeout=2) as response:
                        assert _rejected_submit_json(response, object()) == {}
                with session.stream("POST", base + "/nested", timeout=2) as response:
                    assert _error_code(_rejected_submit_json(response, object())) is None
                with session.stream("POST", base + "/slow", timeout=2) as response:
                    try:
                        assert _rejected_submit_json(response, object()) == {}
                    finally:
                        delayed.set()
        finally:
            server.shutdown()
            thread.join()
