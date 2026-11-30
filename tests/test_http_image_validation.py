"""Compatibility and public validation errors through the two Images endpoints."""
import base64

import pytest

from cgimg.http_image_models import IMPLEMENTED_WEB_MODELS
from tests.test_http_edits import HEADERS, api, picture, post as post_edit


def post_image(client, endpoint, fields):
    if endpoint == "edits":
        return post_edit(client, fields=fields)
    return client.post("/v1/images/generations", headers=HEADERS, json={"prompt": "Draw", **fields})


@pytest.mark.parametrize("endpoint", ["generations", "edits"])
@pytest.mark.parametrize("model", IMPLEMENTED_WEB_MODELS)
@pytest.mark.parametrize("quality,expected,options", [
    ("standard", "auto", {}),
    ("max", "high", {"response_format": "b64_json"}),
    ("auto", "auto", {}),
    ("low", "low", {}),
    ("medium", "medium", {}),
    ("high", "high", {}),
])
def test_quality_and_base64_response(api, endpoint, model, quality, expected, options):
    app, client, seen = api
    output = picture()
    app.state.generate = lambda payload: seen.append(payload) or [{"b64_json": base64.b64encode(output).decode("ascii")}]
    response = post_image(client, endpoint, {"model": model, "quality": quality, **options})
    assert response.status_code == 200
    assert base64.b64decode(response.json()["data"][0]["b64_json"], validate=True) == output
    payload, = seen
    assert (payload.model, payload.quality, payload.response_format) == (model, expected, "b64_json")


@pytest.mark.parametrize("endpoint", ["generations", "edits"])
def test_unsupported_response_format_explains_base64(api, endpoint):
    _, client, seen = api
    response = post_image(client, endpoint, {
        "prompt": "private prompt marker", "quality": "standard", "response_format": "url",
    })
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["type"] == "invalid_request_error"
    assert error["param"] == "response_format"
    assert "response_format" in error["message"] and "b64_json" in error["message"]
    assert "private prompt marker" not in response.text
    assert seen == []


def test_edit_duplicate_field_identifies_n(api):
    _, client, seen = api
    response = post_edit(client, fields={"n": "1"}, extra=[("n", (None, "2"))])
    assert response.status_code == 400
    message = response.json()["error"]["message"].lower()
    assert response.json()["error"]["param"] == "n"
    assert "'n'" in message
    assert any(word in message for word in ("duplicate", "repeat", "once", "multiple"))
    assert seen == []


@pytest.mark.parametrize("bad_data,expected_details", [
    (picture(), ("declared image/jpeg", "detected image/png")),
    (picture("JPEG")[:-2], ("decode",)),
])
def test_edit_identifies_second_bad_reference_without_echoing_input(api, bad_data, expected_details):
    _, client, seen = api
    response = post_edit(client, fields={"prompt": "private prompt marker"}, images=[
        ("image[]", ("first.png", picture(), "image/png")),
        ("image[]", ("private-name.png", bad_data, "image/jpeg")),
    ])
    assert response.status_code == 400
    message = response.json()["error"]["message"].lower()
    assert response.json()["error"]["param"] == "image"
    assert "reference image 2" in message
    assert all(detail in message for detail in expected_details)
    for marker in ("private-name", "private prompt marker"):
        assert marker not in response.text
    assert seen == []


@pytest.mark.parametrize("endpoint", ["generations", "edits"])
def test_unrecognized_fields_keep_client_data_private(api, endpoint):
    _, client, seen = api
    response = post_image(client, endpoint, {
        "private-unexpected-key": "private-field-value", "prompt": "private prompt marker",
    })
    assert response.status_code == 400
    assert response.json()["error"]["param"] is None
    for marker in ("private-unexpected-key", "private-field-value", "private prompt marker"):
        assert marker not in response.text
    assert seen == []
