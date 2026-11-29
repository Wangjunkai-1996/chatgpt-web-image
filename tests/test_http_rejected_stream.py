"""Preserve trusted account evidence when rejected-stream cleanup fails."""
import json
from types import SimpleNamespace

import pytest

from cgimg import http_managed as managed
from cgimg.http_upstream_transport import install_hooks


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

    def report(actual, issue):
        assert actual is work
        assert events[-1] == "close"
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
    assert events == ["snapshot", *(["submit"] if method == "POST" else []),
                      "request", "close", "report"]
