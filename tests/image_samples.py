"""Small offline images for engine output tests."""
import base64
from io import BytesIO
from types import SimpleNamespace

from PIL import Image


def png_bytes():
    buf = BytesIO()
    Image.new("RGBA", (5, 3), (10, 20, 30, 150)).save(buf, "PNG")
    return buf.getvalue()


def png_result():
    return SimpleNamespace(kind="result", text=None, data=[{"b64_json": base64.b64encode(png_bytes()).decode()}])
