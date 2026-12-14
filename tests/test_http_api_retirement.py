"""Verify private HTTP routes independently of image business events."""
import pytest
from fastapi.testclient import TestClient

from cgimg import http_api
from tests.test_http_api import HEADERS, IMAGE, KEY, MODELS
from tests.test_http_image_v2 import post
from tests.test_http_protocol_window import check
from tests.test_http_request_logging import results


@pytest.fixture(autouse=True)
def isolate_http_events(monkeypatch):
    monkeypatch.delenv("CGIMG_IMAGE_EVENT_LOG_DIR", raising=False)


def test_early_requests_are_visible_without_dispatch_or_image_events(caplog):
    app = http_api.create_app(KEY, enable_v2=True)
    app.state.generate = lambda _: pytest.fail("unexpected dispatch")
    caplog.set_level("INFO", logger="uvicorn.error")
    with TestClient(app) as client:
        assert client.get("/v1/models", headers=HEADERS).status_code == 200
        assert post(client, 2, "generate", headers={}).status_code == 401
        assert client.post("/v2/images/generations", content=b"{",
                           headers={**HEADERS, "Content-Type": "application/json"}).status_code == 400
        assert client.get("/healthz").status_code == 200
    counts = app.state.protocol_stats.snapshot()["routes"]
    assert counts["v1.models"]["outcomes"] == {"2xx": 1}
    assert counts["v2.generate"]["outcomes"] == {"4xx": 2}
    assert sum(row["entered"] for row in counts.values()) == 3
    assert all(row["finished"] == row["entered"] and row["in_flight"] == 0 for row in counts.values())
    assert results(caplog) == []


@pytest.mark.parametrize("versions", [(1,), (1, 2), (2,)])
def test_route_matrix(versions, monkeypatch, caplog):
    calls = []
    app = http_api.create_app(KEY, enable_v1=1 in versions, enable_v2=2 in versions)
    app.state.accounts = lambda: [object()]
    app.state.generate = lambda payload: calls.append(payload.n) or [IMAGE]
    read = http_api.read_edit_request
    uploads = []

    async def record_upload(request, model):
        uploads.append(request.url.path)
        return await read(request, model)

    monkeypatch.setattr(http_api, "read_edit_request", record_upload)
    caplog.set_level("INFO", logger="uvicorn.error")
    with TestClient(app, follow_redirects=False) as client:
        for version in (1, 2):
            models = client.get(f"/v{version}/models", headers=HEADERS)
            generate = post(client, version, "generate", count=1)
            edit = post(client, version, "edit", count=1)
            enabled = version in versions
            for operation, response in zip(("models", "generate", "edit"), (models, generate, edit)):
                assert response.status_code == (200 if enabled else 404)
                assert ("summary" in response.json()) == (enabled and version == 2 and operation != "models")
                row = app.state.protocol_stats.snapshot()["routes"][f"v{version}.{operation}"]
                assert row["outcomes"] == {("2xx" if enabled else "404"): 1}
            if enabled:
                assert [item["id"] for item in models.json()["data"]] == MODELS
                assert generate.json()["data"] == edit.json()["data"] == [IMAGE]
    assert uploads == [f"/v{version}/images/edits" for version in versions]
    assert len(calls) == len(results(caplog)) == len(versions) * 2


def test_disable_and_restore_with_real_protocol_reports(caplog):
    """Audit each app lifetime separately, including a rejected legacy request."""
    caplog.set_level("INFO", logger="uvicorn.error")
    for enabled, legacy_status in ((True, 200), (False, None), (False, 404), (True, 200)):
        caplog.clear()
        calls = []
        app = http_api.create_app(KEY, enable_v1=enabled, enable_v2=True)
        app.state.accounts = lambda: [object()]
        app.state.generate = lambda payload: calls.append(payload.n) or [IMAGE]
        with TestClient(app, follow_redirects=False) as client:
            for operation in ("generate", "edit"):
                assert post(client, 2, operation, count=1).json()["data"] == [IMAGE]
            if legacy_status:
                assert post(client, 1, "generate", count=1).status_code == legacy_status

        assert calls == [1] * (3 if enabled else 2)
        report = check(*caplog.messages, exit_code=int(legacy_status is not None))
        assert report["status"] == ("v1_observed" if legacy_status else "window_checked")
        assert report["entered"]["v1.generate"] == int(legacy_status is not None)
        assert report["v2_new_2xx_min"] == 2


def test_no_protocol_rejected_before_dispatcher(monkeypatch):
    monkeypatch.setattr(http_api, "Dispatcher", lambda **kw: pytest.fail("dispatcher was allocated"))
    with pytest.raises(RuntimeError, match="at least one"):
        http_api.create_app(KEY, enable_v1=False, enable_v2=False)


def test_factory_disable_restore_and_bad_configuration(tmp_path, monkeypatch):
    key = tmp_path / "synthetic"
    key.write_text(KEY)
    monkeypatch.setenv("CGIMG_API_KEY_FILE", str(key))
    monkeypatch.setattr(http_api.http_management_api.Settings, "from_env", lambda: None)
    monkeypatch.setenv("CGIMG_ENABLE_IMAGE_API_V2", "1")
    for value in ("0", "1"):
        monkeypatch.setenv("CGIMG_ENABLE_IMAGE_API_V1", value)
        with TestClient(http_api.application()) as client:
            assert client.get("/v1/models", headers=HEADERS).status_code == (404 if value == "0" else 200)
            assert client.get("/v2/models", headers=HEADERS).status_code == 200
    for value in ("", "off", " 0"):
        monkeypatch.setenv("CGIMG_ENABLE_IMAGE_API_V1", value)
        with pytest.raises(RuntimeError, match="CGIMG_ENABLE_IMAGE_API_V1"):
            http_api.application()
