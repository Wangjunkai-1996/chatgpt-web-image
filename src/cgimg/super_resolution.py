"""Local 2x super-resolution with the bundled Real-ESRGAN general x4v3 model."""
from functools import lru_cache
from hashlib import sha256
import os
from pathlib import Path

from PIL import Image

_MODEL = Path(__file__).with_name("models") / "realesr-general-x4v3.onnx"
_SHA256 = "09b757accd747d7e423c1d352b3e8f23e77cc5742d04bae958d4eb8082b76fa4"
_TILE = 192
# Include the convolutional receptive field and the Lanczos filter on each side.
_HALO = 40
MAX_OUTPUT_PIXELS = 20_000_000


class SuperResolutionError(RuntimeError):
    """Local image processing failed."""


def inference_threads() -> int:
    value = int(os.environ.get("CGIMG_UPSCALE_THREADS", "2"))
    if not 1 <= value <= 2:
        raise ValueError("CGIMG_UPSCALE_THREADS must be between 1 and 2")
    return value


@lru_cache(maxsize=1)
def _session():
    try:
        import onnxruntime as ort

        weights = _MODEL.read_bytes()
        if sha256(weights).hexdigest() != _SHA256:
            raise SuperResolutionError("Bundled Real-ESRGAN model failed its SHA-256 check")
        options = ort.SessionOptions()
        options.intra_op_num_threads = inference_threads()
        return ort.InferenceSession(weights, options, providers=["CPUExecutionProvider"])
    except SuperResolutionError:
        raise
    except Exception as exc:
        raise SuperResolutionError("Cannot load Real-ESRGAN. Restore the model and run uv sync --frozen.") from exc


def ensure_upscale_ready() -> None:
    """Check the local runtime and weights before starting a web image request."""
    _session()


def release_upscale_session() -> None:
    """Drop an HTTP preflight session before waiting on upstream generation."""
    _session.cache_clear()


def _upscale_tile(tile: Image.Image, session) -> Image.Image:
    import numpy as np

    rgb = np.asarray(tile, dtype=np.float32) / 255
    tensor = rgb.transpose(2, 0, 1)[None, ...]
    output = session.run(["output"], {"input": tensor})[0][0]
    pixels = (output.transpose(1, 2, 0) * 255).round().clip(0, 255).astype(np.uint8)
    # The model is natively 4x. Reduce the padded tile before trimming its halo.
    return Image.fromarray(pixels).resize((tile.width * 2, tile.height * 2), Image.Resampling.LANCZOS)


def upscale_image(image: Image.Image) -> Image.Image:
    """Double the dimensions of one static image, preserving transparency."""
    return upscale_to_fit(image, (image.width * 2, image.height * 2))


def upscale_to_fit(image: Image.Image, fitted_size: tuple[int, int]) -> Image.Image:
    """Upscale once to the fitted content size, bounding the intermediate canvas."""
    width, height = image.size
    if min(fitted_size) <= 0 or fitted_size[0] * fitted_size[1] > MAX_OUTPUT_PIXELS:
        raise SuperResolutionError("Invalid super-resolution output dimensions or pixel count")
    size = (width * 2, height * 2) if width * height * 4 <= MAX_OUTPUT_PIXELS else fitted_size
    if getattr(image, "is_animated", False):
        raise SuperResolutionError("Super-resolution requires a static image")
    session = _session()
    try:
        rgb = image.convert("RGB")
        output = Image.new("RGB", size)
        for y in range(0, height, _TILE):
            for x in range(0, width, _TILE):
                right, bottom = min(x + _TILE, width), min(y + _TILE, height)
                left, top = max(x - _HALO, 0), max(y - _HALO, 0)
                box = (left, top, min(right + _HALO, width), min(bottom + _HALO, height))
                enlarged = _upscale_tile(rgb.crop(box), session)
                # Round in output coordinates first, then map back to a fractional
                # box in this padded 2x tile. Adjacent patches share the same grid.
                x0, x1 = round(x * size[0] / width), round(right * size[0] / width)
                y0, y1 = round(y * size[1] / height), round(bottom * size[1] / height)
                center = (x0 * 2 * width / size[0] - 2 * left, y0 * 2 * height / size[1] - 2 * top,
                          x1 * 2 * width / size[0] - 2 * left, y1 * 2 * height / size[1] - 2 * top)
                patch = enlarged.resize((x1 - x0, y1 - y0), Image.Resampling.LANCZOS, box=center)
                output.paste(patch, (x0, y0))
        if ("A" in image.getbands() or "transparency" in image.info
                or image.palette is not None and image.palette.mode == "RGBA"):
            alpha = image.convert("RGBA").getchannel("A")
            output.putalpha(alpha.resize(output.size, Image.Resampling.LANCZOS))
        if output.size == fitted_size:
            return output
        return output.resize(fitted_size, Image.Resampling.LANCZOS)
    except Exception as exc:
        raise SuperResolutionError("Real-ESRGAN could not upscale this image") from exc
