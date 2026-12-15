"""Verify retired v1 paths remain visible to the protocol counters."""
import pytest
from fastapi.testclient import TestClient

from cgimg import http_api
from tests.test_http_api import HEADERS, IMAGE, KEY
from tests.test_http_edits import picture
from tests.test_http_image_v2 import post
from tests.test_http_protocol_window import check
from tests.test_http_request_logging import results


@pytest.fixture(autouse=True)
def isolate_http_events(monkeypatch):
    monkeypatch.delenv("CGIMG_IMAGE_EVENT_LOG_DIR", raising=False)


def test_early_requests_are_visible_without_dispatch_or_image_events(caplog):
    app = http_api.create_app(KEY)
    app.state.generate = lambda _: pytest.fail("unexpected dispatch")
    caplog.set_level("INFO", logger="uvicorn.error")
    with TestClient(app) as client:
        assert client.get("/v2/models", headers=HEADERS).status_code == 200
        assert post(client, "generate", headers={}).status_code == 401
        assert client.post("/v2/images/generations", content=b"{",
                           headers={**HEADERS, "Content-Type": "application/json"}).status_code == 400
        assert client.get("/healthz").status_code == 200
    counts = app.state.protocol_stats.snapshot()["routes"]
    assert counts["v2.models"]["outcomes"] == {"2xx": 1}
    assert counts["v2.generate"]["outcomes"] == {"4xx": 2}
    assert sum(row["entered"] for row in counts.values()) == 3
    assert all(row["finished"] == row["entered"] and row["in_flight"] == 0 for row in counts.values())
    assert results(caplog) == []


@pytest.mark.parametrize("legacy_env", [None, ("1", "0")], ids=["defaults", "old-switches"])
def test_factory_retains_v1_counters_without_registering_legacy_routes(tmp_path, monkeypatch, caplog, legacy_env):
    key = tmp_path / "synthetic"
    key.write_text(KEY, encoding="ascii")
    monkeypatch.setenv("CGIMG_API_KEY_FILE", str(key))
    monkeypatch.setenv("CGIMG_HTTP_ACCOUNT_BACKEND", "json")
    monkeypatch.delenv("CGIMG_HTTP_RELEASE_STATE", raising=False)
    monkeypatch.setattr(http_api.http_management_api.Settings, "from_env", lambda: None)
    for index, name in enumerate(("CGIMG_ENABLE_IMAGE_API_V1", "CGIMG_ENABLE_IMAGE_API_V2")):
        if legacy_env is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, legacy_env[index])

    def unexpected(*_args):
        pytest.fail("retired route reached the upload reader or dispatch")

    app = http_api.application()
    app.state.generate = unexpected
    monkeypatch.setattr(http_api, "read_edit_request", unexpected)
    caplog.set_level("INFO", logger="uvicorn.error")
    with TestClient(app, follow_redirects=False) as client:
        legacy = {
            "models": client.get("/v1/models", headers=HEADERS),
            "generate": client.post("/v1/images/generations", headers=HEADERS, json={"prompt": "tree"}),
            "edit": client.post("/v1/images/edits", headers=HEADERS, data={"prompt": "edit"},
                                files={"image": ("ref.png", picture(), "image/png")}),
        }
        assert all(response.status_code == 404 and "summary" not in response.json()
                   for response in legacy.values())
        assert client.get("/v2/models", headers=HEADERS).status_code == 200
    counts = app.state.protocol_stats.snapshot()["routes"]
    for operation in legacy:
        assert counts[f"v1.{operation}"] == {
            "entered": 1, "finished": 1, "in_flight": 0, "outcomes": {"404": 1},
        }
    assert results(caplog) == []


@pytest.mark.parametrize("legacy", [False, True])
def test_protocol_window_reports_rejected_legacy_traffic(caplog, legacy):
    caplog.set_level("INFO", logger="uvicorn.error")
    calls = []
    app = http_api.create_app(KEY)
    app.state.accounts = lambda: [object()]
    app.state.generate = lambda payload: calls.append(payload.n) or [IMAGE]
    with TestClient(app, follow_redirects=False) as client:
        for operation in ("generate", "edit"):
            assert post(client, operation, count=1).json()["data"] == [IMAGE]
        if legacy:
            assert client.post("/v1/images/generations", headers=HEADERS, json={"prompt": "tree"}).status_code == 404

    assert calls == [1, 1]
    report = check(*caplog.messages, exit_code=int(legacy))
    assert report["status"] == ("v1_observed" if legacy else "window_checked")
    assert report["entered"]["v1.generate"] == int(legacy)
    assert report["v2_new_2xx_min"] == 2
