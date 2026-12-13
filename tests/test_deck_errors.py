"""Hard failures must not be reported as partial deck deliveries."""
from unittest.mock import Mock

import pytest
from PIL import Image

from cgimg.branding import deck
from cgimg.engine import decks


@pytest.mark.parametrize("build, args", [
    (decks.build_slide_deck, ()),
    (deck.branded_deck, ("unused-logo.png",)),
    (deck.styled_deck, ("unused-ref.png",)),
])
def test_empty_prompts_fail_before_reading_inputs(build, args, tmp_path):
    out = tmp_path / "slides"
    with pytest.raises(ValueError, match="no prompts provided"):
        build(*args, [], out_dir=str(out))
    assert not out.exists()


@pytest.mark.parametrize("build, attempts, message", [
    (deck.branded_deck, 1, "generation failed"),
    (deck.styled_deck, 6, "no slides could be generated"),
])
def test_non_quota_failure_without_slides_raises(build, attempts, message, tmp_path, monkeypatch):
    generate = Mock(side_effect=RuntimeError("generation failed"))
    monkeypatch.setattr(deck, "extract_brand_colors", lambda path: ["#224466"])
    monkeypatch.setattr(deck, "enhance_prompt", lambda prompt, **kw: prompt)
    monkeypatch.setattr(deck, "generate_image", generate)
    monkeypatch.setattr(deck, "pool_exhausted_reset", lambda: (False, None))
    target = tmp_path / "deck.pptx"
    with pytest.raises(RuntimeError, match=message):
        build("ref.png", ["A", "B"], out_dir=str(tmp_path), out_pptx=str(target))
    assert generate.call_count == attempts
    assert not target.exists()


def test_assembly_error_propagates_and_keeps_completed_image(tmp_path, monkeypatch):
    image = tmp_path / "raw.png"
    Image.new("RGB", (32, 18), "red").save(image)
    content = image.read_bytes()
    generate = Mock(return_value=[str(image)])
    monkeypatch.setattr(decks, "generate_image", generate)
    monkeypatch.setattr(decks, "build_pptx", Mock(side_effect=OSError("save failed")))
    with pytest.raises(OSError, match="save failed"):
        decks.build_slide_deck(["A"], out_dir=str(tmp_path), out_pptx=str(tmp_path / "deck.pptx"))
    generate.assert_called_once()
    assert (tmp_path / "s01.png").read_bytes() == content
