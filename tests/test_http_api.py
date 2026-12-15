"""HTTP adapter contract checks; all upstream work is replaced locally."""
import pytest
from fastapi.testclient import TestClient

from cgimg.http_api import ImageRequest, create_app
from cgimg.sizes import HTTP_SIZE_PRESETS, has_web_aspect


KEY = "test-api-key-long-enough-for-local-tests"
HEADERS = {"Authorization": f"Bearer {KEY}"}
IMAGE = {"b64_json": "aW1hZ2U="}
MODELS = [
    "gpt-image-2",
    "gpt-image-2.5-flare", "gpt-image-2.5-sunburst",
    "gpt-image-2.5-flare-2026-09-08", "gpt-image-2.5-sunburst-2026-09-08",
    "gpt-image-2.6-flare", "gpt-image-2.6-sunburst",
]


@pytest.fixture
def api():
    app = create_app(KEY)
    app.state.accounts = lambda: [{"access_token": "mock-account-token"}]
    app.state.generate = lambda payload: [dict(IMAGE)]
    with TestClient(app) as client:
        yield app, client


def post(client, **fields):
    return client.post(
        "/v2/images/generations", headers=HEADERS,
        json={"model": "gpt-image-2", "prompt": "Draw a tree", **fields},
    )


def assert_error(response, status):
    assert response.status_code == status
    error = response.json()["error"]
    assert isinstance(error["message"], str) and error["message"]
    assert isinstance(error["type"], str) and error["type"]


def test_health_and_authenticated_models(api):
    _, client = api
    assert client.get("/healthz").json()["status"] == "ok"
    response = client.get("/v2/models", headers=HEADERS)
    assert response.status_code == 200
    assert [model["id"] for model in response.json()["data"]] == MODELS


@pytest.mark.parametrize("model", MODELS[1:])
def test_web_models_reach_dispatch_unchanged(api, model):
    app, client = api
    seen = []
    app.state.generate = lambda payload: seen.append(payload.model) or [dict(IMAGE)]
    assert post(client, model=model).status_code == 200
    assert seen == [model]


@pytest.mark.parametrize("authorization", [None, "Bearer wrong", "Basic abc"])
def test_api_requires_bearer_without_running_engine(api, authorization):
    app, client = api
    app.state.generate = lambda payload: pytest.fail("unauthorized generation")
    headers = {} if authorization is None else {"Authorization": authorization}
    for path in ("/v2/models", "/readyz"):
        assert_error(client.get(path, headers=headers), 401)
    assert_error(client.post("/v2/images/generations", headers=headers,
                             json={"prompt": "Draw a tree"}), 401)


def test_empty_accounts_are_not_ready_and_never_generate(api):
    app, client = api
    app.state.accounts = lambda: []
    app.state.generate = lambda payload: pytest.fail("unconfigured generation")
    assert_error(client.get("/readyz", headers=HEADERS), 503)
    assert_error(post(client), 503)
    assert client.get("/healthz").status_code == 200


def test_readiness_does_not_expose_account_credentials(api):
    _, client = api
    response = client.get("/readyz", headers=HEADERS)
    assert response.status_code == 200
    assert "mock-account-token" not in response.text


@pytest.mark.parametrize("fields", [
    {"model": "gpt-6"}, {"prompt": ""}, {"prompt": "  "},
    {"prompt": "x" * 32001}, {"n": 0}, {"n": 5},
    {"size": "bogus"}, {"size": "../../auth.json"},
    {"quality": "ultra"}, {"response_format": "url"},
    {"stream": "true"}, {"stream": 1}, {"stream": None}, {"stream": []},
    {"partial_images": False}, {"partial_images": 0.0}, {"partial_images": -1},
    {"partial_images": "0"}, {"partial_images": 1}, {"output_format": "tiff"},
    {"out_dir": "/tmp/escape"},
    {"upscale": "true"},
])
def test_invalid_requests_fail_before_engine(api, fields):
    app, client = api
    app.state.generate = lambda payload: pytest.fail("invalid generation")
    assert_error(post(client, **fields), 400)


def test_invalid_json_uses_openai_error_shape(api):
    _, client = api
    response = client.post("/v2/images/generations", headers=HEADERS,
                           content="{not json")
    assert_error(response, 400)


def test_generation_preserves_data_and_normalizes_auto_size(api):
    app, client = api
    seen = []

    def generate(payload):
        seen.append(payload)
        return [dict(IMAGE)]

    app.state.generate = generate
    response = post(client, size="auto", quality="high", user="local-user")
    assert response.status_code == 200
    assert response.json()["data"] == [IMAGE]
    assert isinstance(response.json()["created"], int)
    assert seen[0].size == "1:1"
    assert seen[0].quality == "high"
    assert seen[0].model == "gpt-image-2"
    assert seen[0].output_format == "png"
    assert seen[0].upscale is None
    assert seen[0].frame_count is None
    assert seen[0].frame_duration_ms is None


@pytest.mark.parametrize("ratio,size", HTTP_SIZE_PRESETS.items())
def test_generation_accepts_size_presets(api, ratio, size):
    app, client = api
    seen = []
    app.state.generate = lambda payload: seen.append(payload) or [dict(IMAGE)]
    assert post(client, size=ratio).status_code == 200
    width, height = map(int, size.split("x"))
    assert seen[0].target_size == (width, height)
    rw, rh = map(int, ratio.split(":"))
    assert width * rh == height * rw
    assert width % 16 == height % 16 == 0
    assert not has_web_aspect(width, height)


@pytest.mark.parametrize("output_format, options", [
    ("png", {"upscale": True}), ("jpeg", {}), ("webp", {}), ("gif", {}),
    ("gif", {"frame_count": 2, "frame_duration_ms": 100}),
    ("gif", {"frame_count": 64, "frame_duration_ms": 10, "size": "64x64"}),
])
def test_formats_and_animation_options_reach_dispatch(api, output_format, options):
    app, client = api
    seen = []
    app.state.generate = lambda payload: seen.append(payload) or [dict(IMAGE)]
    fields = dict(model="gpt-image-2.6-flare", prompt="test", output_format=output_format, **options)
    request = ImageRequest(**fields)
    assert request.frame_count == options.get("frame_count")
    assert request.frame_duration_ms == options.get("frame_duration_ms")
    assert post(client, **fields).status_code == 200
    assert [payload.model_dump() for payload in seen] == [request.model_dump()]


@pytest.mark.parametrize("fields", [
    {"model": "gpt-image-2.6"}, {"model": "gpt-image-2.6-flare-unknown"},
    {"model": "gpt-image-2", "output_format": "gif"},
    {"model": "gpt-image-2.5-flare", "output_format": "gif"},
    {"upscale": True},
    {"output_format": "png", "frame_count": 2},
    {"output_format": "jpeg", "frame_duration_ms": 100},
    {"frame_count": 0}, {"frame_count": 1}, {"frame_count": 65},
    {"frame_count": -1}, {"frame_count": "2"},
    {"frame_count": 2.5}, {"frame_count": True},
    {"frame_count": 64, "size": "4096x4096"},
    {"frame_duration_ms": 0}, {"frame_duration_ms": -1},
    {"frame_duration_ms": 1}, {"frame_duration_ms": 101}, {"frame_duration_ms": 655360},
    {"frame_duration_ms": "100"}, {"frame_duration_ms": 100.5},
    {"frame_duration_ms": True},
])
def test_invalid_animation_options_never_reach_the_engine(api, fields):
    app, client = api
    app.state.generate = lambda payload: pytest.fail("invalid animation generation")
    assert_error(post(client, **{"model": "gpt-image-2.6-sunburst", "output_format": "gif", **fields}), 400)


def test_partial_generation_keeps_completed_images(api):
    _, client = api
    response = post(client, n=4)
    assert response.status_code == 200
    assert response.json()["data"] == [IMAGE]


def test_engine_error_is_redacted_and_next_request_can_succeed(api):
    app, client = api

    def fail(payload):
        raise RuntimeError("secret-upstream-token and private account details")

    app.state.generate = fail
    response = post(client)
    assert_error(response, 502)
    assert "secret-upstream-token" not in response.text
    assert "private account" not in response.text
    app.state.generate = lambda payload: [dict(IMAGE)]
    assert post(client).status_code == 200


def test_local_upscale_failure_is_actionable_and_redacted(api):
    from cgimg.super_resolution import SuperResolutionError
    app, client = api

    def fail(_):
        raise SuperResolutionError("private model path")

    app.state.generate = fail
    response = post(client, upscale=True)
    assert_error(response, 503)
    assert response.json()["error"]["code"] == "upscale_failed"
    assert "private model path" not in response.text


@pytest.mark.parametrize("stream", [False, True])
def test_exhausted_dispatch_capacity_returns_retryable_error(api, stream):
    from cgimg.http_dispatch import CapacityError

    app, client = api
    def generate(payload):
        raise CapacityError("private account details")

    app.state.generate = generate
    response = post(client, stream=stream)
    assert_error(response, 429)
    assert response.headers["Retry-After"] == "10"
    assert "private account" not in response.text
