"""Check the real HTTP image conversion without accounts or network calls."""
import base64
import io
from types import SimpleNamespace

import pytest
from PIL import Image

from cgimg import http_generate as adapter
from cgimg.http_api import ImageEditRequest, ImageRequest
from services.config import config


def encoded_image(fmt="PNG", size=(8, 6)):
    buffer = io.BytesIO()
    Image.new("RGB", size, color=(12, 45, 78)).save(buffer, format=fmt)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def result(*encoded):
    return SimpleNamespace(kind="result", data=[{"b64_json": item} for item in encoded])


def assert_png(item, size=(8, 6)):
    raw = base64.b64decode(item["b64_json"], validate=True)
    assert raw.startswith(b"\x89PNG\r\n\x1a\n")
    with Image.open(io.BytesIO(raw)) as image:
        image.load()
        assert image.format == "PNG"
        assert image.size == size


@pytest.fixture(autouse=True)
def restore_thinking(monkeypatch):
    monkeypatch.setattr(adapter.image_thinking, "_level", None)


@pytest.mark.parametrize("fmt", ["JPEG", "PNG"])
def test_parameters_and_valid_png_without_changing_driving_model(monkeypatch, fmt):
    seen = []
    monkeypatch.setitem(config.data, "default_upstream_model_name", "gpt-6")

    def outputs(request):
        seen.append(request)
        assert config.default_upstream_model_name == "gpt-6"
        yield result(encoded_image(fmt), encoded_image(fmt))

    monkeypatch.setattr(adapter, "stream_image_outputs_with_pool", outputs)
    data = adapter.generate_images(ImageRequest(
        prompt="Draw a tree", model="gpt-image-2", size="16:9", quality="high", n=2,
    ))
    assert len(data) == 2
    for item in data:
        assert_png(item)
    assert seen[0].model == "gpt-image-2"
    assert seen[0].prompt == "Draw a tree"
    assert seen[0].size == "1920x1080"
    assert seen[0].quality == "high"
    assert seen[0].n == 2
    assert seen[0].response_format == "b64_json"
    assert config.default_upstream_model_name == "gpt-6"


def test_stops_at_n_even_when_backend_returns_extra_images(monkeypatch):
    advanced = []

    def outputs(request):
        yield result(encoded_image(), encoded_image(), encoded_image())
        advanced.append(True)

    monkeypatch.setattr(adapter, "stream_image_outputs_with_pool", outputs)
    data = adapter.generate_images(ImageRequest(prompt="Draw", n=2))
    assert len(data) == 2
    assert not advanced


@pytest.mark.parametrize("edit", [False, True])
def test_generation_and_edit_return_exact_explicit_size(monkeypatch, edit):
    reference = "data:image/png;base64," + encoded_image()
    options = {"prompt": "Draw", "size": "2048 X 1536"}
    payload = (ImageEditRequest(**options, reference_images=(reference,)) if edit
               else ImageRequest(**options))

    def outputs(request):
        assert request.size == "2048x1536"
        assert request.images == ([reference] if edit else [])
        yield result(encoded_image(size=(1448, 1086)))

    def upscale(image, fitted_size):
        assert image.size == (1448, 1086) and fitted_size == (2048, 1536)
        return image.resize(fitted_size)

    monkeypatch.setattr(adapter.super_resolution, "upscale_to_fit", upscale)
    monkeypatch.setattr(adapter, "stream_image_outputs_with_pool", outputs)
    data = adapter.generate_images(payload)
    assert_png(data[0], (2048, 1536))


def test_messages_and_empty_results_do_not_become_images(monkeypatch):
    outputs = [SimpleNamespace(kind="message", text="No image yet"),
               SimpleNamespace(kind="progress", text="Working"),
               SimpleNamespace(kind="result", data=[{}, {"b64_json": ""}])]
    monkeypatch.setattr(adapter, "stream_image_outputs_with_pool", lambda request: iter(outputs))
    assert adapter.generate_images(ImageRequest(prompt="Draw")) == []


@pytest.mark.parametrize("partial", [False, True])
def test_engine_failure_propagates_only_before_first_completed_image(monkeypatch, partial):
    original_formatter = adapter.conversation.format_image_result

    def outputs(request):
        if partial:
            yield result(encoded_image())
        adapter.image_thinking.set_thinking("extended")
        raise RuntimeError("upstream stopped")

    monkeypatch.setattr(adapter, "stream_image_outputs_with_pool", outputs)
    payload = ImageRequest(prompt="Draw", n=2)
    if partial:
        data = adapter.generate_images(payload)
        assert len(data) == 1
        assert_png(data[0])
    else:
        with pytest.raises(RuntimeError, match="upstream stopped"):
            adapter.generate_images(payload)
    assert adapter.image_thinking.current() is None
    assert adapter.conversation.format_image_result is original_formatter


def test_thinking_resets_before_generation_and_after_early_success(monkeypatch):
    adapter.image_thinking.set_thinking("max")

    def outputs(request):
        assert adapter.image_thinking.current() is None
        adapter.image_thinking.set_thinking("extended")
        yield result(encoded_image())

    monkeypatch.setattr(adapter, "stream_image_outputs_with_pool", outputs)
    assert len(adapter.generate_images(ImageRequest(prompt="Draw"))) == 1
    assert adapter.image_thinking.current() is None


@pytest.mark.parametrize("encoded", ["not-valid-base64!", "bm90IGFuIGltYWdl"])
def test_corrupt_images_are_rejected(monkeypatch, encoded):
    original_formatter = adapter.conversation.format_image_result
    captured = []

    def outputs(request):
        formatted = adapter.conversation.format_image_result(
            [{"b64_json": encoded}], request.prompt, request.response_format,
        )
        yield SimpleNamespace(kind="result", data=formatted["data"])

    monkeypatch.setattr(adapter, "stream_image_outputs_with_pool", outputs)
    monkeypatch.setattr(adapter.diag, "capture", lambda _work, _error, **kw: captured.append(kw["code"]))
    with pytest.raises(adapter.InvalidImageOutput):
        adapter.generate_images(ImageRequest(prompt="Draw"))
    assert captured == ["invalid_image"]
    assert adapter.conversation.format_image_result is original_formatter
    assert adapter.image_thinking.current() is None


@pytest.mark.parametrize("fault,code", [(ValueError(), "invalid_image"), (OSError(), "invalid_image"),
                                       (PermissionError(13, "test"), "local_processing_error"),
                                       (RuntimeError(), "local_processing_error")])
def test_managed_image_validation_keeps_original_exception(monkeypatch, fault, code):
    from cgimg import http_diagnostics as diag, http_upstream
    work = SimpleNamespace()
    captured = []
    monkeypatch.setattr(diag, "enter", lambda *args: None)
    monkeypatch.setattr(diag, "capture", lambda lease, exc, **kw: captured.append((lease, exc, kw["code"])))
    monkeypatch.setattr(http_upstream, "outputs", lambda *_: iter([result("opaque")]))
    def invalid(*args, **kwargs):
        raise fault
    monkeypatch.setattr(adapter, "checked_image", invalid)
    with pytest.raises(adapter.InvalidImageOutput):
        adapter.generate_images(ImageRequest(prompt="Draw"), work)
    assert captured == [(work, fault, code)]
    assert fault.__traceback__ is not None


@pytest.mark.parametrize("stream", [False, True])
def test_base64_transport_only_decodes_during_validation(monkeypatch, stream):
    encoded = encoded_image()
    second = encoded_image("JPEG")
    original_formatter = adapter.conversation.format_image_result
    original_decode = base64.b64decode
    decoded = []
    stored = []

    def decode(value, *args, **kwargs):
        decoded.append((value, kwargs.get("validate", False)))
        return original_decode(value, *args, **kwargs)

    def save(raw, base_url):
        stored.append((raw, base_url))
        return "https://images.example/output.png"

    def outputs(request):
        formatter = adapter.conversation.format_image_result
        formatted = formatter([
            {}, {"b64_json": " "}, {"b64_json": f"  {encoded}\n", "revised_prompt": " Updated "},
            {"b64_json": second, "revised_prompt": " "},
        ], request.prompt, request.response_format, created=17, message="unused")
        assert formatted == {"created": 17, "data": [
            {"b64_json": encoded, "url": "", "revised_prompt": "Updated"},
            {"b64_json": second, "url": "", "revised_prompt": "Draw"},
        ]}
        assert formatter([{}], request.prompt, request.response_format, created=17, message="Empty") == {
            "created": 17, "data": [], "message": "Empty",
        }
        assert decoded == []
        assert stored == []

        from_url_formatter = formatter([{"b64_json": encoded}], request.prompt, "url", "https://images.example", 19)
        assert from_url_formatter == {"created": 19, "data": [
            {"url": "https://images.example/output.png", "revised_prompt": "Draw"},
        ]}
        assert stored == [(original_decode(encoded), "https://images.example")]
        assert decoded == [(encoded, False)]
        decoded.clear()
        stored.clear()
        yield SimpleNamespace(kind="result", data=formatted["data"])

    monkeypatch.setattr(base64, "b64decode", decode)
    monkeypatch.setattr(adapter.conversation, "save_image_bytes", save)
    monkeypatch.setattr(adapter, "stream_image_outputs_with_pool", outputs)
    data = adapter.generate_images(ImageRequest(prompt="Draw", stream=stream))
    item, = data
    assert {key: value for key, value in item.items() if key != "b64_json"} == (
        {"size": "8x6", "output_format": "png"} if stream else {})
    assert decoded == [(encoded, True)]
    assert stored == []
    assert adapter.conversation.format_image_result is original_formatter

    adapter.conversation.format_image_result([{"b64_json": encoded}], "Outside HTTP", "b64_json")
    assert stored == [(original_decode(encoded), None)]
    assert_png(data[0])


@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize("valid", [False, True])
def test_stream_cleanup_preserves_validated_result_and_original_error(monkeypatch, tmp_path, caplog,
                                                                      managed, valid):
    from cgimg import http_managed, http_managed_usage, http_upstream
    from tests.test_http_web_models import generation_work

    original_formatter = adapter.conversation.format_image_result
    work = generation_work(tmp_path, monkeypatch) if managed else None

    def outputs(_request):
        if work is not None:
            http_managed.mark_submit(work)
        try:
            yield result(encoded_image() if valid else "not-valid-base64!")
        finally:
            raise RuntimeError("private cleanup details")

    monkeypatch.setattr(adapter, "stream_image_outputs_with_pool", outputs)
    monkeypatch.setattr(http_upstream, "outputs", lambda _work, request: outputs(request))
    if valid:
        data = adapter.generate_images(ImageRequest(prompt="Draw"), work)
        assert len(data) == 1
        assert_png(data[0])
    else:
        with pytest.raises(adapter.InvalidImageOutput):
            adapter.generate_images(ImageRequest(prompt="Draw"), work)
    if work is not None:
        http_managed_usage.finish(work, None if valid else "invalid_image")
        row = http_managed.query("model-test", 1)["row"]
        event, = row["recent_usage"]
        assert (event["outcome"], event["charge"]) == (
            ("success", "used") if valid else ("failure", "unknown"))
    assert adapter.conversation.format_image_result is original_formatter
    assert adapter.image_thinking.current() is None
    assert "image_stream_cleanup_failed" in caplog.text
    assert "private cleanup details" not in caplog.text


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_managed_accounting_failure_cannot_become_success(monkeypatch, tmp_path, cleanup_fails):
    from cgimg import http_accounts, http_managed, http_managed_usage, http_upstream
    from tests.test_http_web_models import generation_work

    work = generation_work(tmp_path, monkeypatch)
    http_managed.mark_submit(work)

    def outputs(_work, _request):
        try:
            yield result(encoded_image())
        finally:
            if cleanup_fails:
                raise RuntimeError("private cleanup details")

    def unavailable(_rows):
        raise http_accounts.StoreUnavailable("private storage details")

    monkeypatch.setattr(http_upstream, "outputs", outputs)
    with monkeypatch.context() as storage_fault:
        storage_fault.setattr(http_accounts, "_save_all", unavailable)
        with pytest.raises(http_accounts.StoreUnavailable):
            adapter.generate_images(ImageRequest(prompt="Draw"), work)
    http_managed_usage.finish(work, "worker_failed", exit_code=1)
    row = http_managed.query("model-test", 1)["row"]
    event, = row["recent_usage"]
    assert row["quota_remaining"] is None and row["state"] == "quota_wait"
    with http_accounts._locked():
        _, stored = http_accounts._find(http_accounts._read_all(), work.account_id)
        assert stored[http_accounts.MANAGED_FIELD]["quota_remaining"] == 2
    assert (event["outcome"], event["charge"]) == ("failure", "unknown")


@pytest.mark.parametrize("editing", [False, True])
@pytest.mark.parametrize("correlated", [False, True])
def test_managed_4k_processing_failure_settles_only_a_correlated_source(
    monkeypatch, tmp_path, editing, correlated,
):
    from cgimg import http_managed, http_managed_usage, http_upstream
    from tests.test_http_web_models import generation_work

    work = generation_work(tmp_path, monkeypatch)
    image = encoded_image()
    reference = "data:image/png;base64," + image
    options = dict(prompt="Draw", size="3840x2160")
    payload = ImageEditRequest(**options, reference_images=(reference,)) if editing else ImageRequest(**options)
    event = {"conversation_id": "test-conversation"}
    if correlated:
        event["raw"] = {"conversation_id": "test-conversation"}
    monkeypatch.setattr(adapter.conversation, "conversation_events", lambda *_: iter([event]))

    def outputs(actual, request):
        assert request.images == ([reference] if editing else [])
        http_managed.mark_submit(actual)
        list(adapter.conversation.conversation_events(None))
        output = result(image)
        output.conversation_id = "test-conversation"
        yield output

    def fail_upscale(*_):
        raise adapter.super_resolution.SuperResolutionError("synthetic inference failure")

    monkeypatch.setattr(http_upstream, "outputs", outputs)
    monkeypatch.setattr(adapter.super_resolution, "upscale_to_fit", fail_upscale)
    with pytest.raises(adapter.super_resolution.SuperResolutionError):
        adapter.generate_images(payload, work)
    http_managed_usage.finish(work, "upscale_failed")
    http_managed_usage.finish(work, "upscale_failed")
    row = http_managed.query("model-test", 1)["row"]
    attempt, = row["recent_usage"]
    assert (attempt["outcome"], attempt["charge"]) == ("failure", "used" if correlated else "unknown")
    assert row["successful_images_total"] == 0
    assert row["quota_remaining"] == (1 if correlated else None)


@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize("stream", [False, True])
def test_gif_uses_web_route_and_keeps_hooks_until_stream_closes(monkeypatch, managed, stream):
    from cgimg import http_upstream
    from cgimg import http_managed
    from services.openai_backend_api import OpenAIBackendAPI
    initial = OpenAIBackendAPI._extract_image_tool_records
    original_formatter = adapter.conversation.format_image_result
    monkeypatch.setitem(config.data, "default_upstream_model_name", "gpt-5-5")
    image = io.BytesIO()
    frames = [Image.new("RGB", (8, 6), color=color) for color in ("red", "blue")]
    frames[0].save(image, format="GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
    encoded = base64.b64encode(image.getvalue()).decode("ascii")
    closed, generated = [], []
    work = SimpleNamespace() if managed else None
    def outputs(request):
        assert request.model == "gpt-image-2"
        assert config.default_upstream_model_name == "gpt-image-2.6-flare"
        assert "animation.frame_count to exactly 2" in request.prompt
        assert "animation.frame_duration_ms to exactly 100" in request.prompt
        assert OpenAIBackendAPI._extract_image_tool_records is not initial
        try:
            assert adapter.conversation.format_image_result is not original_formatter
            formatted = adapter.conversation.format_image_result(
                [{"b64_json": encoded}], request.prompt, request.response_format,
            )
            yield SimpleNamespace(kind="result", data=formatted["data"])
        finally:
            assert config.default_upstream_model_name == "gpt-image-2.6-flare"
            assert OpenAIBackendAPI._extract_image_tool_records is not initial
            closed.append(True)
    monkeypatch.setattr(adapter, "stream_image_outputs_with_pool", outputs)
    monkeypatch.setattr(http_upstream, "outputs", lambda actual, req: outputs(req) if actual is work else pytest.fail("wrong lease"))
    monkeypatch.setattr(http_managed, "generated", generated.append)
    payload = ImageRequest(prompt="Draw", model="gpt-image-2.6-flare", size="64x64", output_format="gif",
                           frame_count=2, frame_duration_ms=100, stream=stream)
    expected = {"b64_json": encoded}
    if stream:
        expected.update(size="8x6", output_format="gif")
    assert adapter.generate_images(payload, work) == [expected]
    assert closed == [True]
    assert generated == ([work] if managed else [])
    assert config.default_upstream_model_name == "gpt-5-5"
    assert OpenAIBackendAPI._extract_image_tool_records is initial
    assert adapter.conversation.format_image_result is original_formatter


@pytest.mark.parametrize("case", ["empty", "early", "cleanup", "truncated", "single", "parse_error"])
def test_gif_edit_filters_reference_before_completion_and_restores_hooks(monkeypatch, case):
    from services.openai_backend_api import OpenAIBackendAPI
    from tests.test_http_image_output import image_bytes
    from tests.test_http_web_gif import message

    def hooks():
        return (adapter.conversation.update_conversation_state,
                OpenAIBackendAPI._extract_image_tool_records, OpenAIBackendAPI.download_image_bytes,
                OpenAIBackendAPI._upload_image, OpenAIBackendAPI._start_image_generation,
                OpenAIBackendAPI._resolve_image_urls, OpenAIBackendAPI.resolve_conversation_image_urls,
                OpenAIBackendAPI._poll_image_results)

    initial = hooks()
    formatter = adapter.conversation.format_image_result
    backend = OpenAIBackendAPI.__new__(OpenAIBackendAPI)
    backend._cgimg_reference_ids = {"gif-original"}
    echo = message(nested=True)
    final = message(nested=True)
    final["content"]["parts"][0]["asset_pointer"] = "sediment://new-animation"
    raw = image_bytes("GIF", frames=1 if case == "single" else 2, duration=110)
    encoded = base64.b64encode(raw[:-1] if case == "truncated" else raw).decode()
    closed = []

    def outputs(request):
        assert request.images == list(payload.reference_images)
        assert backend._extract_image_tool_records({"messages": [echo]}) == []
        records = backend._extract_image_tool_records({"messages": [echo, final]})
        assert records == [{"message_id": "1", "create_time": 1, "file_ids": [], "sediment_ids": ["new-animation"]}]
        try:
            if case == "empty":
                return
            if case == "parse_error":
                raise ValueError("fixture parse error")
            yield result(encoded)
            pytest.fail("unnecessary stream read")
        finally:
            closed.append(hooks())
            if case in {"cleanup", "truncated"}:
                raise RuntimeError("fixture cleanup error")

    monkeypatch.setattr(adapter, "stream_image_outputs_with_pool", outputs)
    payload = ImageEditRequest(prompt="Animate", model="gpt-image-2.6-flare", output_format="gif", stream=True,
                               frame_count=2, frame_duration_ms=110,
                               reference_images=("data:image/png;base64," + encoded_image(),))
    if case in {"truncated", "single"}:
        with pytest.raises(adapter.InvalidImageOutput):
            adapter.generate_images(payload)
    elif case == "parse_error":
        with pytest.raises(ValueError, match="fixture parse error"):
            adapter.generate_images(payload)
    elif case == "empty":
        assert adapter.generate_images(payload) == []
    else:
        assert adapter.generate_images(payload) == [{"b64_json": encoded, "size": "8x6", "output_format": "gif"}]
        with Image.open(io.BytesIO(raw)) as image:
            assert (image.n_frames, image.info["loop"]) == (2, 3)
            for index in range(2):
                image.seek(index)
                assert image.info["duration"] == 110
    during_close, = closed
    assert all(active is not old for active, old in zip(during_close, initial))
    assert hooks() == initial
    assert adapter.conversation.format_image_result is formatter
    monkeypatch.setattr(adapter, "stream_image_outputs_with_pool", lambda _: iter([result(encoded_image())]))
    assert_png(adapter.generate_images(ImageRequest(prompt="Static"))[0])


def test_invalid_second_image_cannot_turn_into_partial_success(monkeypatch):
    closed = []

    def outputs(request):
        try:
            yield result(encoded_image(), "bm90IGFuIGltYWdl")
        finally:
            closed.append(True)
    monkeypatch.setattr(adapter, "stream_image_outputs_with_pool", outputs)
    with pytest.raises(adapter.InvalidImageOutput):
        adapter.generate_images(ImageRequest(prompt="Draw", n=2))
    assert closed == [True]
