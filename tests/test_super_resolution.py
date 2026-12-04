import numpy as np
from PIL import Image
import pytest
from hashlib import sha256
import sys
from types import SimpleNamespace

from cgimg import super_resolution as sr


def test_tiled_inference_matches_single_tile_and_preserves_alpha(monkeypatch):
    rgba = np.random.default_rng(42).integers(0, 256, size=(73, 77, 4), dtype=np.uint8)
    image = Image.fromarray(rgba)
    expected = np.asarray(sr.upscale_image(image)).astype(int)
    monkeypatch.setattr(sr, "_TILE", 32)
    actual = np.asarray(sr.upscale_image(image)).astype(int)
    assert actual.shape == (146, 154, 4)
    assert np.abs(expected - actual).max() <= 1
    alpha = image.getchannel("A").resize((154, 146), Image.Resampling.LANCZOS)
    np.testing.assert_array_equal(actual[:, :, 3], np.asarray(alpha))


def test_oversize_output_rejected_before_inference(monkeypatch):
    monkeypatch.setattr(sr, "MAX_OUTPUT_PIXELS", 400)
    monkeypatch.setattr(sr, "_session", lambda: pytest.fail("model was invoked"))
    with pytest.raises(sr.SuperResolutionError, match="pixel"):
        sr.upscale_image(Image.new("RGB", (10, 11)))


def test_fractional_fit_avoids_oversize_working_canvas_and_matches_full_resize(monkeypatch):
    image = Image.fromarray(np.random.default_rng(9).integers(0, 256, (73, 77, 3), dtype=np.uint8))
    size = (97, 92)
    expected = np.asarray(sr.upscale_image(image).resize(size, Image.Resampling.LANCZOS)).astype(int)

    monkeypatch.setattr(sr, "MAX_OUTPUT_PIXELS", size[0] * size[1])
    monkeypatch.setattr(sr, "_TILE", 29)
    result = np.asarray(sr.upscale_to_fit(image, size)).astype(int)
    assert result.shape == (92, 97, 3)
    assert np.abs(expected - result).max() <= 1


@pytest.mark.parametrize("threads", [1, 2])
def test_inference_thread_configuration_and_preflight_release(monkeypatch, threads):
    sr._session.cache_clear()
    calls = []
    weights = b"verified-model"
    monkeypatch.setattr(sr, "_MODEL", SimpleNamespace(read_bytes=lambda: weights))
    monkeypatch.setattr(sr, "_SHA256", sha256(weights).hexdigest())
    monkeypatch.setenv("CGIMG_UPSCALE_THREADS", str(threads))

    def create(model, options, providers):
        calls.append((model, options.intra_op_num_threads, providers))
        return object()

    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(
        SessionOptions=SimpleNamespace, InferenceSession=create))
    try:
        sr.ensure_upscale_ready()
        assert calls == [(weights, threads, ["CPUExecutionProvider"])]
        assert sr._session.cache_info().currsize == 1
        sr.release_upscale_session()
        assert sr._session.cache_info().currsize == 0
    finally:
        sr._session.cache_clear()
