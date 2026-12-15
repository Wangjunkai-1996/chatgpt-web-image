from pathlib import Path
from zipfile import ZipFile

import pytest
from PIL import Image
from pptx import Presentation
from pptx.util import Inches
from cgimg.ppt.builder import build_pptx


def _sample_png(p: Path, w=1672, h=941):
    Image.new("RGB", (w, h), (26, 58, 140)).save(p)


def test_build_169_deck(tmp_path):
    imgs = []
    for i in range(2):
        ip = tmp_path / f"s{i}.png"
        _sample_png(ip)
        imgs.append(str(ip))
    out = tmp_path / "deck.pptx"
    result = build_pptx(imgs, str(out), aspect="16:9")
    assert Path(result).exists()
    prs = Presentation(result)
    assert len(prs.slides) == 2
    assert round(prs.slide_width / Inches(1), 2) == 13.33
    assert round(prs.slide_height / Inches(1), 2) == 7.5


def test_failed_save_preserves_existing_deck(tmp_path, monkeypatch):
    image = tmp_path / "slide.png"
    _sample_png(image, 32, 18)
    out = tmp_path / "deck.pptx"
    build_pptx([str(image)], str(out))
    original = out.read_bytes()
    write_entry = ZipFile.writestr

    def fail_after_entry(archive, *args, **kwargs):
        write_entry(archive, *args, **kwargs)
        raise OSError("simulated disk write failure")

    monkeypatch.setattr(ZipFile, "writestr", fail_after_entry)
    with pytest.raises(OSError, match="simulated disk write failure"):
        build_pptx([str(image)], str(out))
    assert out.read_bytes() == original
    assert set(tmp_path.iterdir()) == {image, out}


def test_empty_raises(tmp_path):
    with pytest.raises(ValueError):
        build_pptx([], str(tmp_path / "x.pptx"))


def test_missing_image_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        build_pptx([str(tmp_path / "nope.png")], str(tmp_path / "x.pptx"))


def test_unknown_aspect_raises(tmp_path):
    ip = tmp_path / "s.png"
    _sample_png(ip)
    with pytest.raises(ValueError):
        build_pptx([str(ip)], str(tmp_path / "x.pptx"), aspect="banana")
