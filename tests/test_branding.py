import base64
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageChops
from pptx import Presentation
import pytest

from cgimg import server, super_resolution
from cgimg.branding import deck
from cgimg.branding.colors import extract_brand_colors
from cgimg.branding.composite import overlay_logo
from cgimg.engine import generate
from cgimg.engine.enhance import template_enhance


def test_extract_colors_finds_dominant(tmp_path):
    # Logo: mostly navy with a gold block, on transparent bg.
    img = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
    for x in range(100):
        for y in range(100):
            if x < 70:
                img.putpixel((x, y), (26, 58, 140, 255))   # navy
            else:
                img.putpixel((x, y), (201, 160, 76, 255))  # gold
    p = tmp_path / "logo.png"; img.save(p)
    colors = extract_brand_colors(str(p), max_colors=2)
    assert len(colors) >= 1
    assert all(c.startswith("#") and len(c) == 7 for c in colors)
    # navy should be the most prominent (70% of opaque pixels)
    # allow quantization: just assert a blue-ish dominant color is first
    r, g, b = int(colors[0][1:3],16), int(colors[0][3:5],16), int(colors[0][5:7],16)
    assert b > r and b > g  # blue dominant


def test_extract_ignores_transparent(tmp_path):
    img = Image.new("RGBA", (50, 50), (0, 0, 0, 0))  # fully transparent
    for x in range(50):
        for y in range(25):
            img.putpixel((x, y), (10, 200, 50, 255))  # green top half
    p = tmp_path / "logo.png"; img.save(p)
    colors = extract_brand_colors(str(p))
    r, g, b = int(colors[0][1:3],16), int(colors[0][3:5],16), int(colors[0][5:7],16)
    assert g > r and g > b  # green dominant, transparent ignored


def test_overlay_logo_keeps_base_size(tmp_path):
    base = Image.new("RGB", (1672, 941), (20, 20, 30)); bp = tmp_path / "base.png"; base.save(bp)
    logo = Image.new("RGBA", (200, 80), (255, 0, 0, 255)); lp = tmp_path / "logo.png"; logo.save(lp)
    out = tmp_path / "out.png"
    res = overlay_logo(str(bp), str(lp), str(out), position="top-left", scale=0.15)
    assert Path(res).exists()
    im = Image.open(res)
    assert im.size == (1672, 941)  # base size unchanged


def test_overlay_tall_logo_preserves_entire_mark_and_margin(tmp_path):
    base_path = tmp_path / "base.png"
    logo_path = tmp_path / "logo.png"
    out = tmp_path / "branded.png"
    base = Image.new("RGB", (320, 180), "white")
    base.save(base_path)
    logo = Image.new("RGBA", (24, 120), "red")
    logo.paste("green", (0, 108, 24, 120))
    logo.save(logo_path)

    overlay_logo(str(base_path), str(logo_path), str(out), position="bottom-right")

    with Image.open(out) as result:
        assert ImageChops.difference(result, base).getbbox() == (278, 10, 310, 170)
        assert result.getpixel((290, 15)) == (255, 0, 0)
        assert result.getpixel((290, 165)) == (0, 128, 0)


def test_overlay_bad_position(tmp_path):
    base = Image.new("RGB", (100, 100), (0,0,0)); bp = tmp_path / "b.png"; base.save(bp)
    logo = Image.new("RGBA", (10, 10), (255,0,0,255)); lp = tmp_path / "l.png"; logo.save(lp)
    with pytest.raises(ValueError):
        overlay_logo(str(bp), str(lp), str(tmp_path/"o.png"), position="middle")


def test_branded_deck_places_original_logo_after_upscaling(tmp_path, monkeypatch):
    background = (20, 40, 60)
    native = BytesIO()
    Image.new("RGB", (100, 56), background).save(native, format="PNG")
    encoded = base64.b64encode(native.getvalue()).decode("ascii")
    logo_path = tmp_path / "logo.png"
    logo = Image.new("RGBA", (40, 20), (0, 0, 255, 128))
    logo.putpixel((6, 6), (255, 0, 0, 255))
    logo.putpixel((7, 6), (0, 255, 0, 255))
    logo.putpixel((8, 6), (255, 0, 255, 0))
    logo.save(logo_path)

    def outputs(request):
        assert "Product introduction" in request.prompt
        assert "bottom-right" in request.prompt
        yield SimpleNamespace(kind="result", data=[{"b64_json": encoded}])

    monkeypatch.setattr(deck, "enhance_prompt", template_enhance)
    monkeypatch.setattr(deck, "ensure_upscale_ready", lambda: None)
    monkeypatch.setattr(generate, "stream_image_outputs_with_pool", outputs)
    monkeypatch.setattr(super_resolution, "ensure_upscale_ready", lambda: None)
    monkeypatch.setattr(super_resolution, "upscale_image",
                        lambda image: image.resize((image.width * 2, image.height * 2), Image.Resampling.NEAREST))

    result = server.branded_deck(str(logo_path), ["Product introduction"],
                                 out_pptx=str(tmp_path / "branded.pptx"), out_dir=str(tmp_path / "slides"),
                                 logo_position="bottom-right", logo_scale=0.2, upscale=True)

    path, = result["image_paths"]
    with Image.open(path) as slide:
        assert slide.size == (200, 112)
        difference = ImageChops.difference(slide, Image.new("RGB", slide.size, background))
        assert difference.getbbox() == (154, 86, 194, 106)
        assert slide.getpixel((154, 86)) == (10, 20, 158)
        assert slide.getpixel((160, 92)) == (255, 0, 0)
        assert slide.getpixel((161, 92)) == (0, 255, 0)
        assert slide.getpixel((162, 92)) == background
    presentation = Presentation(result["path"])
    assert len(presentation.slides) == 1
    assert presentation.slides[0].shapes[0].image.blob == Path(path).read_bytes()
