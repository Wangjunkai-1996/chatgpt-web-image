"""Bound every recovery read to the same budget, including signed downloads."""
from types import SimpleNamespace

from curl_cffi import CurlOpt
import pytest

from cgimg import http_upstream_transport as transport
from cgimg.http_web_gif import use_gif_results
from tests.test_http_web_models import Response, backend


USER_ID = "79426548-427d-42b7-9533-10da43efa958"
USER_MESSAGE = {"id": USER_ID, "author": {"role": "user"}}


@pytest.mark.parametrize("messages,expected", [
    ([USER_MESSAGE], USER_ID),
    ([], None),
    ([USER_MESSAGE, USER_MESSAGE], None),
    ([{"id": USER_ID, "author": {"role": "assistant"}}], None),
    ([{"id": "invalid", "author": {"role": "user"}}], None),
])
def test_capture_only_single_submitted_user_message(monkeypatch, backend, messages, expected):
    work = SimpleNamespace(purpose="generate")
    monkeypatch.setattr(transport.managed, "snapshot", lambda _: None)
    monkeypatch.setattr(transport.managed, "mark_submit", lambda _: None)
    transport.install_hooks(backend, work)
    payload = {"messages": messages, "parent_message_id": USER_ID}
    backend.session.post(backend.base_url + "/backend-api/f/conversation/prepare", json=payload)
    assert not hasattr(work, "submitted_message_id")
    backend.session.post(backend.base_url + "/backend-api/f/conversation", json=payload)
    assert getattr(work, "submitted_message_id", None) == expected


@pytest.mark.parametrize("gif", [False, True])
def test_recovery_budget_spans_result_read_resolution_and_download(monkeypatch, backend, gif):
    work = SimpleNamespace(purpose="generate", image_recovery_deadline=106.0)
    now = [100.0]
    monkeypatch.setattr(transport, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(transport.managed, "snapshot", lambda _: None)
    original_options = {CurlOpt.TCP_KEEPALIVE: 1}
    backend.session.curl_options = original_options
    backend.session.get = lambda url, **kwargs: backend.session.request("GET", url, **kwargs)
    calls = []
    signed = "https://files.example.test/image"

    def request(method, url, **kwargs):
        assert method == "GET" and kwargs["allow_redirects"] is False
        calls.append((url, kwargs["timeout"]))
        now[0] += 2
        response = Response()
        response.json = lambda: {"download_url": signed}
        if url == signed:
            assert kwargs["headers"]["Authorization"] == ""
            if gif:
                assert kwargs["stream"]
                assert backend.session.curl_options == {**original_options, CurlOpt.TIMEOUT_MS: 2000}
                response.iter_content = lambda: iter([b"GIF89a"])
            else:
                response.content = b"fixture"
        return response

    backend.session.request = request
    transport.install_hooks(backend, work)
    backend._get_conversation("case")
    urls = backend.resolve_conversation_image_urls("case", [], ["asset"], poll=False)
    if gif:
        with use_gif_results():
            assert backend.download_image_bytes(urls) == [b"GIF89a"]
    else:
        assert backend.download_image_bytes(urls) == [b"fixture"]
    assert backend.session.curl_options is original_options
    assert calls == [(backend.base_url + "/backend-api/conversation/case", 6),
                     (backend.base_url + "/backend-api/conversation/case/attachment/asset/download", 4),
                     (signed, 2)]
    with pytest.raises(TimeoutError):
        backend.download_image_bytes(urls)
    with pytest.raises(RuntimeError, match="only permits GET"):
        backend.session.post(backend.base_url + "/backend-api/f/conversation")
    assert len(calls) == 3


def test_stalled_stream_ends_at_curl_deadline_without_a_second_submit(monkeypatch, backend):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Event, Thread
    import time

    from curl_cffi.requests import Session
    from services.openai_backend_api import ImageStreamHardTimeoutError

    release = Event()
    sends = []

    class Stalled(BaseHTTPRequestHandler):
        def do_POST(self):
            sends.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b"data: start\n\n")
            self.wfile.flush()
            release.wait(4)

        def log_message(self, *_):
            pass

    work = SimpleNamespace(purpose="generate", upstream_evidence={})
    monkeypatch.setattr(transport.managed, "snapshot", lambda _: None)
    monkeypatch.setattr(transport.managed, "mark_submit", lambda _: None)
    with ThreadingHTTPServer(("127.0.0.1", 0), Stalled) as server, Session(trust_env=False) as session:
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            backend.session = session
            session.headers["Authorization"] = "Bearer synthetic-access"
            original_request = session.request
            options = session.curl_options

            def local_request(method, url, **kwargs):
                assert 0 < session.curl_options[CurlOpt.TIMEOUT_MS] <= 750
                return original_request(method, f"http://127.0.0.1:{server.server_port}/fixture", **kwargs)

            session.request = local_request
            transport.install_hooks(backend, work)
            work.deadline = time.monotonic() + 0.75
            response = session.post(backend.base_url + "/backend-api/f/conversation", stream=True, timeout=5)
            assert session.curl_options is options
            stream = backend._iter_sse_payloads_capped(response, 5)
            assert next(stream) == "start"
            with pytest.raises(ImageStreamHardTimeoutError):
                next(stream)
            assert sends == ["/fixture"]
            evidence = work.upstream_evidence
            assert 0 <= evidence["close_start_ms"] <= evidence["close_end_ms"] < 3000
        finally:
            release.set()
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("budget,expected", [(5, [5, 3]), (2, [2])])
def test_poll_retry_respects_earlier_recovery_deadline(monkeypatch, backend, budget, expected):
    url = backend.base_url + "/backend-api/conversation/case"
    work = SimpleNamespace(purpose="generate", image_recovery_deadline=100 + budget, result_poll=(url, 200))
    now = [100.0]

    def advance(seconds):
        now[0] += seconds

    monkeypatch.setattr(transport, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=advance))
    monkeypatch.setattr(transport.managed, "snapshot", lambda _: None)
    monkeypatch.setattr(transport.managed, "may_have_submitted", lambda _: True)
    monkeypatch.setattr(transport.managed, "record_issue", lambda *_: None)
    timeouts = []

    def request(method, _url, **kwargs):
        assert method == "GET"
        timeouts.append(kwargs["timeout"])
        if len(timeouts) == 1:
            advance(1)
            raise ConnectionError("synthetic transport failure")
        return Response()

    backend.session.request = request
    transport.install_hooks(backend, work)
    if len(expected) == 1:
        with pytest.raises(ConnectionError):
            backend.session.request("GET", url, timeout=60)
    else:
        assert backend.session.request("GET", url, timeout=60).status_code == 200
    assert timeouts == expected
