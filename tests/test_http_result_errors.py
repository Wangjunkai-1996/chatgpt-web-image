"""Lock the private v2 error contract before any image stream starts."""
import pytest

from cgimg.http_image_trace import ImageResultError, RESULT_ERROR_CODES
from tests.test_http_api import HEADERS, KEY, api, post
from tests.test_http_edits import post as edit
from tests.test_http_request_logging import results


EXPECTED = {
    "content_policy_violation": (
        400, "content_policy_violation", "invalid_request_error", None,
        "The image request was blocked by upstream content policy.",
    ),
    "local_file_required": (
        422, "image_local_file_required", "invalid_request_error", "prompt",
        "The upstream needs a local file or project to fulfill the prompt. "
        "Describe the image directly, upload a reference image through the image edits endpoint, "
        "or run the local project and save its output on your device.",
    ),
    "text_only_response": (
        502, "image_text_only", "server_error", None,
        "The upstream replied with text and returned no image. "
        "Describe the desired image directly and include any required visual references.",
    ),
    "image_result_missing": (
        502, "image_result_missing", "server_error", None,
        "The upstream signaled an image result or tool activity, but no image was available to return.",
    ),
    "image_upstream_turn_error": (
        502, "image_upstream_turn_error", "server_error", None,
        "The upstream ended the image request with an error and returned no image.",
    ),
    "result_poll_timeout": (
        502, "image_request_timeout", "server_error", None,
        "The upstream did not return an image before result polling timed out. The generation outcome is unknown.",
    ),
    "upstream_quota_exhausted": (
        502, "image_upstream_quota_exhausted", "server_error", None,
        "The upstream account reported insufficient image generation quota. No image was returned.",
    ),
}


def test_result_code_view_matches_public_contract():
    assert RESULT_ERROR_CODES == {reason: fields[1] for reason, fields in EXPECTED.items()}


def _assert_failure(api, caplog, route, stream, reason, expected):
    app, client = api
    caplog.set_level("INFO", logger="uvicorn.error")
    seen = []

    def fail(payload):
        seen.append(payload.stream)
        error = ImageResultError(reason)
        error.args = ("fixture-internal-details",)
        raise error

    app.state.generate = fail
    if route == "edit":
        response = edit(client, headers=HEADERS, fields={"prompt": "fixture-prompt", "stream": str(stream).lower()})
    else:
        response = post(client, prompt="fixture-prompt", stream=stream)
    assert seen == [stream]
    status, code, kind, param, message = expected
    assert response.status_code == status
    assert response.headers["content-type"] == "application/json"
    assert {"retry-after", "www-authenticate", "param"}.isdisjoint(response.headers)
    assert response.json() == {
        "error": {"type": kind, "code": code, "param": param, "message": message},
        "summary": {"outcome": "failed", "requested_images": 1, "response_images": 0, "reason": code},
    }

    event, = results(caplog)
    assert event.pop("duration_ms") >= 0
    assert event == {
        "event": "image_request_result", "route": route, "requested_images": 1, "response_images": 0,
        "outcome": "failed", "http_status": status, "error_code": code, "transport": "json",
        "request_stage": "dispatch", **({"error_param": param} if param else {}),
    }
    for marker in (KEY, "fixture-prompt", "fixture-internal-details", "fixture-unknown-reason", "data:image/"):
        assert marker not in response.text and marker not in caplog.text
        assert all(marker not in name and marker not in value for name, value in response.headers.multi_items())


@pytest.mark.parametrize("route", ["generate", "edit"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("reason", EXPECTED)
def test_result_error_before_headers_is_json(api, caplog, route, stream, reason):
    _assert_failure(api, caplog, route, stream, reason, EXPECTED[reason])


@pytest.mark.parametrize("route", ["generate", "edit"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("reason", ["fixture-unknown-reason", ["fixture-unknown-reason"]], ids=["unknown", "malformed"])
def test_unknown_result_reason_falls_back_to_safe_error(api, caplog, route, stream, reason):
    _assert_failure(api, caplog, route, stream, reason, (
        502, "image_generation_failed", "server_error", None,
        "Image generation failed before an image was returned. The upstream result is unknown.",
    ))
