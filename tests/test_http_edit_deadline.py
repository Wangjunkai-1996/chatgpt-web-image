"""Exercise edit upload deadline and cancellation using local ASGI requests."""
import json

import anyio
import pytest
from starlette.requests import ClientDisconnect

from cgimg import http_edits
from tests.test_http_api import HEADERS, IMAGE, api
from tests.test_http_image_v2 import api as dual_api
from tests.test_http_edits import picture, post as edit
from tests.test_http_request_deadline import clock


@pytest.mark.parametrize("disconnect", [False, True], ids=["deadline", "disconnect"])
@pytest.mark.parametrize("version", [1, 2])
def test_edit_ends_incomplete_upload_and_releases_spool_and_slot(dual_api, monkeypatch, caplog, disconnect, version):
    app, client = dual_api
    calls, parsed, messages = [], [], []
    app.state.generate = lambda payload: calls.append(payload) or [IMAGE]
    monkeypatch.setenv("CGIMG_TASK_TIMEOUT", "1")
    caplog.set_level("INFO", logger="uvicorn.error")

    class TrackingParser(http_edits._EditMultipartParser):
        spool_max_size = 8

        async def parse(self):
            parsed.append(self)
            return await super().parse()

    monkeypatch.setattr(http_edits, "_EditMultipartParser", TrackingParser)
    part = (b'--boundary\r\nContent-Disposition: form-data; name="image"; filename="ref.png"\r\n'
            b'Content-Type: image/png\r\n\r\n' + picture())
    scope = {"type": "http", "method": "POST", "path": f"/v{version}/images/edits", "query_string": b"",
             "headers": [(b"authorization", HEADERS["Authorization"].encode()),
                         (b"content-type", b"multipart/form-data; boundary=boundary")]}

    async def exercise():
        incoming = iter([{"type": "http.request", "body": part, "more_body": True}])

        async def receive():
            if message := next(incoming, None):
                return message
            files = parsed[0]._files_to_close_on_error
            assert files and all(file.tell() > 8 for file in files)
            if disconnect:
                return {"type": "http.disconnect"}
            await anyio.sleep_forever()

        async def send(message):
            messages.append(message)

        with anyio.fail_after(5):
            await app(scope, receive, send)

    if disconnect:
        with pytest.raises(ClientDisconnect):
            client.portal.call(exercise)
    else:
        client.portal.call(exercise)
        start, body = messages
        assert start["status"] == 504
        assert b"retry-after" not in dict(start["headers"])
        assert json.loads(body["body"])["error"]["code"] == "image_request_timeout"
    assert calls == []
    counts = app.state.protocol_stats.snapshot()["routes"][f"v{version}.edit"]
    assert counts["outcomes"] == {("disconnect" if disconnect else "5xx"): 1}
    assert all(file.closed for file in parsed[0]._files_to_close_on_error)
    results = [json.loads(record.getMessage()) for record in caplog.records
               if record.getMessage().startswith('{"event":"image_request_result"')]
    if disconnect:
        assert results == []
    else:
        event, = results
        assert (event["route"], event["requested_images"], event["response_images"]) == ("edit", None, 0)
        assert (event["http_status"], event["error_code"]) == (504, "image_request_timeout")
    assert edit(client, headers=HEADERS).status_code == 200
    assert len(calls) == 1


def test_edit_rechecks_deadline_after_sync_validation(api, monkeypatch, clock):
    app, client = api
    validate = http_edits._validated_request
    files = []
    app.state.generate = lambda _: pytest.fail("expired edit reached dispatch")

    def slow_validate(form, request_type):
        files.extend(field.file for _, field in form.multi_items() if hasattr(field, "file"))
        result = validate(form, request_type)
        clock.now = 111
        assert files and all(not file.closed for file in files)
        return result

    monkeypatch.setattr(http_edits, "_validated_request", slow_validate)
    response = edit(client, headers=HEADERS)
    assert response.status_code == 504
    assert response.json()["error"]["code"] == "image_request_timeout"
    assert all(file.closed for file in files)
