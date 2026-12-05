"""Editing requests retain validated references through HTTP worker boundaries."""
import base64
import io
import json
import runpy
from types import SimpleNamespace

import pytest
from PIL import Image

from cgimg import http_generate, http_worker
from cgimg.http_api import ImageEditRequest, ImageRequest
from services.config import config
from services.openai_backend_api import OpenAIBackendAPI


def reference():
    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), "blue").save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize("stream", [False, True])
def test_edit_passes_references_and_result_through_worker_ipc(monkeypatch, tmp_path, capsys, managed, stream):
    from cgimg import http_dispatch, http_managed, http_upstream
    from tests.test_http_web_models import generation_work
    item = reference()
    payload = ImageEditRequest(prompt="Make the ball red", model="gpt-image-2.5-flare", reference_images=(item,),
                               size="128x64", output_format="webp", stream=stream)
    initial = OpenAIBackendAPI._upload_image
    closed = []

    def outputs(request):
        assert request.images == [item]
        assert request.model == "gpt-image-2"
        assert config.default_upstream_model_name == payload.model
        assert OpenAIBackendAPI._upload_image is not initial
        if work is not None:
            http_managed.mark_submit(work)
        try:
            yield SimpleNamespace(kind="result", data=[{"b64_json": item.partition(",")[2]}])
        finally:
            assert OpenAIBackendAPI._upload_image is not initial
            closed.append(True)

    work = generation_work(tmp_path, monkeypatch) if managed else None
    monkeypatch.setattr(http_generate, "stream_image_outputs_with_pool", outputs)
    monkeypatch.setattr(http_upstream, "outputs", lambda actual, request: outputs(request)
                        if actual is work else pytest.fail("wrong lease"))
    monkeypatch.setattr(http_managed, "claim_generation", lambda *_: work)
    monkeypatch.setattr(http_worker, "seed_pool_hint", lambda: None)

    def communicate(stdin, timeout):
        monkeypatch.setattr(http_worker.sys, "stdin", io.StringIO(stdin))
        http_worker._generate(work)
        return capsys.readouterr().out, ""

    if managed:
        child = SimpleNamespace(returncode=0, communicate=communicate)
        monkeypatch.setattr(http_dispatch.subprocess, "Popen", lambda *args, **kwargs: child)
    else:
        monkeypatch.setattr(http_dispatch, "claim_account", lambda *args, **kwargs: "test-lease")
        monkeypatch.setattr(http_dispatch, "release_account", lambda *_: None)

        def run(args, *, input, timeout, **kwargs):
            stdout, _ = communicate(input, timeout)
            return SimpleNamespace(returncode=0, stdout=stdout)

        monkeypatch.setattr(http_dispatch.subprocess, "run", run)
    image, = http_dispatch.run_image(work.account_id if managed else "test-account", payload)
    with Image.open(io.BytesIO(base64.b64decode(image.pop("b64_json"), validate=True))) as delivered:
        assert (delivered.size, delivered.format) == ((128, 64), "WEBP")
    assert image == ({"size": "128x64", "output_format": "webp"} if stream else {})
    assert closed == [True]
    assert OpenAIBackendAPI._upload_image is initial


@pytest.mark.parametrize("editing", [False, True])
def test_worker_deserializes_generations_and_edits_without_losing_references(monkeypatch, capsys, editing):
    item = reference()
    payload = (ImageEditRequest(prompt="Edit", reference_images=(item,)) if editing
               else ImageRequest(prompt="Generate"))
    seen = []
    monkeypatch.setattr(http_worker.sys, "argv", ["worker", "account-fixture"])
    monkeypatch.setattr(http_worker.sys, "stdin", io.StringIO(payload.model_dump_json()))
    monkeypatch.setattr(http_worker, "bind_account", lambda _: None)
    monkeypatch.setattr(http_worker, "seed_pool_hint", lambda: None)
    monkeypatch.setattr(http_generate, "generate_images", lambda request, **_: seen.append(request) or [])
    http_worker.main()
    assert type(seen[0]) is type(payload)
    assert getattr(seen[0], "reference_images", ()) == ((item,) if editing else ())
    assert json.loads(capsys.readouterr().out) == {"data": []}


def test_worker_rejects_empty_edit_instead_of_silently_generating(monkeypatch):
    monkeypatch.setattr(http_worker.sys, "argv", ["worker", "account-fixture"])
    monkeypatch.setattr(http_worker.sys, "stdin", io.StringIO('{"prompt":"Edit","reference_images":[]}'))
    monkeypatch.setattr(http_worker, "bind_account", lambda _: None)
    monkeypatch.setattr(http_worker, "seed_pool_hint", lambda: None)
    monkeypatch.setattr(http_generate, "generate_images", lambda *_a, **_k: pytest.fail("invalid edit submitted"))
    with pytest.raises(ValueError):
        http_worker.main()


def test_managed_worker_reports_original_exception_and_keeps_output_private(monkeypatch, capsys):
    from cgimg import http_diagnostics, http_managed
    captured = []
    work = SimpleNamespace(purpose="generate")
    error = RuntimeError("private request contents")

    def fail(_request, **kwargs):
        assert kwargs["work"] is work
        raise error

    monkeypatch.setattr(http_worker.sys, "argv", ["worker", "account-fixture", "test-lease"])
    monkeypatch.setattr(http_worker.sys, "stdin", io.StringIO('{"prompt":"private prompt"}'))
    monkeypatch.setattr(http_managed, "open_work", lambda *_: work)
    monkeypatch.setattr(http_generate, "generate_images", fail)
    monkeypatch.setattr(http_diagnostics, "capture", lambda w, exc: captured.append((w, exc)))
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(http_worker.__file__, run_name="__main__")
    assert stopped.value.code == 1 and captured == [(work, error)]
    trace = error.__traceback__
    while trace.tb_next:
        trace = trace.tb_next
    assert trace.tb_frame.f_code is fail.__code__
    assert capsys.readouterr() == ("", "")
