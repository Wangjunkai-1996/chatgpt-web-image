"""Ensure GIF downloads stop at the byte limit and preserve transport guards."""
import pytest

from cgimg import http_image_output as output
from cgimg.http_upstream_transport import install_hooks
from cgimg.http_web_gif import use_gif_results
from services.openai_backend_api import OpenAIBackendAPI
from utils.helper import UpstreamHTTPError


class Response:
    def __init__(self, chunks=(), *, length=None, status=200):
        self.chunks = chunks
        self.status_code = status
        self.headers = {} if length is None else {"Content-Length": length}
        self.text = "{}"
        self.closed = False
        self.read = 0

    @property
    def content(self):
        pytest.fail("GIF downloads must not buffer response.content")

    def iter_content(self):
        for chunk in self.chunks:
            self.read += 1
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    def close(self):
        self.closed = True


class Session:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.headers = {"Authorization": "Bearer fixture-token"}
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return next(self.responses)

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)


def backend(*responses):
    client = OpenAIBackendAPI.__new__(OpenAIBackendAPI)
    client.session = Session(responses)
    client.access_token = "fixture-token"
    return client


def test_streams_exact_bytes_and_deduplicates_without_content_buffering():
    first, second = Response([b"GIF", b"89a"]), Response([b"GIF89a"])
    client = backend(first, second)
    original = OpenAIBackendAPI.download_image_bytes
    with use_gif_results():
        assert client.download_image_bytes(["first", "second"]) == [b"GIF89a"]
    assert all(call[2] == {"timeout": 120, "stream": True} for call in client.session.calls)
    assert first.closed and second.closed
    assert OpenAIBackendAPI.download_image_bytes is original


@pytest.mark.parametrize("length,read", [("7", 0), (None, 2), ("2", 2), ("invalid", 2)])
def test_declared_or_streamed_overflow_aborts_and_closes(monkeypatch, length, read):
    monkeypatch.setattr(output, "MAX_IMAGE_BYTES", 6)
    response = Response([b"GIF89a", b"!", b"must not read"], length=length)
    with pytest.raises(output.InvalidImageOutput, match="size limit"):
        with use_gif_results():
            backend(response).download_image_bytes(["fixture"])
    assert response.read == read
    assert response.closed


def test_exact_byte_limit_is_accepted(monkeypatch):
    monkeypatch.setattr(output, "MAX_IMAGE_BYTES", 6)
    response = Response([b"GIF", b"89a"], length="6")
    with use_gif_results():
        assert backend(response).download_image_bytes(["fixture"]) == [b"GIF89a"]
    assert response.closed


@pytest.mark.parametrize("status,chunks,error", [
    (403, [], UpstreamHTTPError), (200, [b"GIF", OSError("fixture failure")], OSError),
])
def test_http_and_interrupted_stream_errors_close_response_and_restore(status, chunks, error):
    response = Response(chunks, status=status)
    original = OpenAIBackendAPI.download_image_bytes
    with pytest.raises(error):
        with use_gif_results():
            backend(response).download_image_bytes(["fixture"])
    assert response.closed
    assert OpenAIBackendAPI.download_image_bytes is original


def test_existing_managed_guard_strips_bearer_for_signed_origin(monkeypatch):
    from cgimg import http_managed as managed
    snapshots = []
    monkeypatch.setattr(managed, "snapshot", lambda work: snapshots.append(work))
    response = Response([b"GIF89a"])
    client = backend(response)
    client._stream_picture_conversation = lambda *_: iter(())
    work = object()
    install_hooks(client, work)
    with use_gif_results():
        assert client.download_image_bytes(["https://files.example.test/signed"]) == [b"GIF89a"]
    options = client.session.calls[0][2]
    assert options["headers"]["Authorization"] == ""
    assert options["allow_redirects"] is False
    assert options["stream"] is True
    assert snapshots == [work]
    assert response.closed


@pytest.mark.parametrize("status", [401, 403, 500])
@pytest.mark.parametrize("report_fails", [False, True])
def test_managed_rejected_download_closes_response_before_return(monkeypatch, status, report_fails):
    from cgimg import http_managed as managed
    monkeypatch.setattr(managed, "snapshot", lambda _: None)
    issues = []

    def report(_work, issue):
        issues.append(issue)
        if report_fails:
            raise RuntimeError("fixture persistence failure")

    monkeypatch.setattr(managed, "record_issue", report)
    response = Response(status=status)
    client = backend(response)
    client._stream_picture_conversation = lambda *_: iter(())
    install_hooks(client, object())
    expected = RuntimeError if report_fails else managed.UpstreamIssue
    with pytest.raises(expected):
        with use_gif_results():
            client.download_image_bytes(["https://chatgpt.com/backend-api/estuary/content"])
    assert issues[0].kind == "transient"
    assert response.read == 0
    assert response.closed
