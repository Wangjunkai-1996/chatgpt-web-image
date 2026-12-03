"""Exercise the styled deck's requests and PPTX with an offline upstream."""
import base64
from io import BytesIO
from types import SimpleNamespace


from cgimg import server
from cgimg.branding import deck
from cgimg.engine import generate, image_thinking


def test_styled_deck_enhances_each_slide_once_and_preserves_partial_order(monkeypatch, tmp_path):
    reference = tmp_path / "ref.png"
    Image.new("RGB", (24, 14), "#224466").save(reference)
    encoded = base64.b64encode(reference.read_bytes()).decode()
    expanded, requests, palettes = [], [], []

    def enhance(prompt, *, style, brand_colors):
        expanded.append(prompt)
        palettes.append(brand_colors)
        assert style == "slide"
        return f"Layout for {prompt}"

    def stream(request):
        requests.append(request)
        assert image_thinking.current() == "max"
        if len(requests) == 3:
            raise RuntimeError("quota exhausted")
        output = BytesIO()
        Image.new("RGB", (32, 18), (len(requests), 0, 0)).save(output, format="PNG")
        return [SimpleNamespace(kind="result", data=[{"b64_json": base64.b64encode(output.getvalue()).decode()}])]

    def unexpected_rewrite(*args, **kwargs):
        raise AssertionError("styled deck already enhanced this prompt")

    monkeypatch.setattr(deck, "enhance_prompt", enhance)
    monkeypatch.setattr(deck, "pool_exhausted_reset", lambda: (True, "RESET"))
    monkeypatch.setattr(generate, "enhance_prompt", unexpected_rewrite)
    monkeypatch.setattr(generate, "template_enhance", unexpected_rewrite)
    monkeypatch.setattr(generate, "stream_image_outputs_with_pool", stream)

    result = server.styled_deck(str(reference), ["First", "Second", "Third", "Fourth"],
                               out_pptx=str(tmp_path / "deck.pptx"), out_dir=str(tmp_path / "slides"))

    assert expanded == ["First", "Second", "Third"]
    assert len(requests) == 3
    for prompt, request in zip(expanded, requests, strict=True):
        assert request.prompt.startswith(f"Layout for {prompt}")
        assert request.prompt.count("create a NEW slide") == 1
        assert request.images == [encoded]
    assert result["incomplete"] is True
    assert (result["generated"], result["total"], result["reset_at"]) == (2, 4, "RESET")
    assert result["brand_colors"] and palettes == [result["brand_colors"]] * 3
    slides = Presentation(result["path"]).slides
    assert len(slides) == 2
    for index, slide in enumerate(slides, 1):
        with Image.open(BytesIO(slide.shapes[0].image.blob)) as image:
            assert image.getpixel((0, 0)) == (index, 0, 0)
    assert image_thinking.current() is None
from PIL import Image
from pptx import Presentation
