"""Partial decks on quota exhaustion or skipped slides."""
import asyncio
from io import BytesIO
import json
from pathlib import Path

from PIL import Image
from pptx import Presentation
import pytest

from cgimg import server
from cgimg.branding import deck
from cgimg.engine import decks


@pytest.mark.parametrize("tool, args", [
    (server.generate_slide_deck, (["Slide"],)),
    (server.branded_deck, ("missing-logo.png", ["Slide"])),
    (server.styled_deck, ("missing-ref.png", ["Slide"])),
])
@pytest.mark.parametrize("aspect", ["2048x1024", "4:3"])
def test_deck_rejects_unsupported_pptx_aspect_before_image_work(tool, args, aspect, tmp_path):
    out = tmp_path / "must-not-exist"
    with pytest.raises(ValueError, match="unsupported ppt aspect"):
        tool(*args, aspect=aspect, out_dir=str(out))
    assert not out.exists()


def _fake_png(path):
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n")


def test_partial_on_exhaustion(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    n = {"i": 0}

    def fake_gen(prompt, **kw):
        n["i"] += 1
        if n["i"] == 3:
            raise RuntimeError("boom")
        p = out / f"raw{n['i']}.png"
        _fake_png(p)
        return [str(p)]

    monkeypatch.setattr(decks, "generate_image", fake_gen)
    monkeypatch.setattr(decks, "build_pptx", lambda imgs, outp, aspect: str(outp))
    monkeypatch.setattr(decks, "pool_exhausted_reset",
                        lambda: (True, "2026-06-15T14:30:00+00:00"))
    res = decks.build_slide_deck(["A", "B", "C", "D"], out_dir=str(out),
                                 out_pptx=str(tmp_path / "d.pptx"), enhance=False)
    assert res["incomplete"] is True
    assert res["generated"] == 2 and res["total"] == 4
    assert res["reset_at"] == "2026-06-15T14:30:00+00:00"
    assert len(res["image_paths"]) == 2 and res["path"]


def test_exhaust_at_slide_one_writes_no_pptx(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    built = {"n": 0}
    monkeypatch.setattr(decks, "generate_image",
                        lambda prompt, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(decks, "build_pptx",
                        lambda *a, **k: built.update(n=built["n"] + 1) or "x")
    monkeypatch.setattr(decks, "pool_exhausted_reset", lambda: (True, "RESET"))
    res = decks.build_slide_deck(["A", "B"], out_dir=str(out),
                                 out_pptx=str(tmp_path / "d.pptx"), enhance=False)
    assert res["generated"] == 0 and res["path"] is None and res["incomplete"] is True
    assert built["n"] == 0  # no empty deck written


def test_non_quota_error_reraises(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setattr(decks, "generate_image",
                        lambda prompt, **kw: (_ for _ in ()).throw(RuntimeError("content policy")))
    monkeypatch.setattr(decks, "pool_exhausted_reset", lambda: (False, None))
    with pytest.raises(RuntimeError, match="content policy"):
        decks.build_slide_deck(["A"], out_dir=str(out),
                               out_pptx=str(tmp_path / "d.pptx"), enhance=False)


def test_full_success_is_not_incomplete(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    k = {"i": 0}

    def gen(prompt, **kw):
        k["i"] += 1
        p = out / f"raw{k['i']}.png"
        _fake_png(p)
        return [str(p)]

    monkeypatch.setattr(decks, "generate_image", gen)
    monkeypatch.setattr(decks, "build_pptx", lambda imgs, outp, aspect: str(outp))
    res = decks.build_slide_deck(["A", "B"], out_dir=str(out),
                                 out_pptx=str(tmp_path / "d.pptx"), enhance=False)
    assert res["incomplete"] is False
    assert res["generated"] == 2 == res["total"]
    assert res["reset_at"] is None


def test_branded_partial_keeps_brand_colors(tmp_path, monkeypatch):
    import cgimg.branding.deck as bd
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setattr(bd, "extract_brand_colors", lambda p: ["#123456"])
    monkeypatch.setattr(bd, "enhance_prompt", lambda prompt, **kw: prompt)
    monkeypatch.setattr(bd, "overlay_logo", lambda src, logo, dst, **k: _fake_png(dst))
    monkeypatch.setattr(bd, "pool_exhausted_reset", lambda: (True, "RESET"))
    monkeypatch.setattr(decks, "build_pptx", lambda imgs, outp, aspect: str(outp))
    n = {"i": 0}

    def fake_gen(prompt, **kw):
        n["i"] += 1
        if n["i"] == 2:
            raise RuntimeError("boom")
        p = out / f"raw{n['i']}.png"
        _fake_png(p)
        return [str(p)]

    monkeypatch.setattr(bd, "generate_image", fake_gen)
    res = bd.branded_deck("logo.png", ["A", "B", "C"], out_dir=str(out),
                          out_pptx=str(tmp_path / "d.pptx"))
    assert res["incomplete"] is True
    assert res["generated"] == 1 and res["total"] == 3
    assert res["brand_colors"] == ["#123456"]
    assert res["reset_at"] == "RESET"


@pytest.mark.parametrize("tool,skip,stop,old,expected,missing", [
    (tool, None, stop, old, expected, missing)
    for tool in ("generate_slide_deck", "branded_deck", "styled_deck")
    for stop, old, expected, missing in [
        (None, False, "ABCD", []),
        ("C", False, "AB", [3, 4]),
        ("A", False, "", [1, 2, 3, 4]),
        ("A", True, "", [1, 2, 3, 4]),
    ]
] + [
    ("styled_deck", "B", None, False, "ACD", [2]),
    ("styled_deck", "B", "D", False, "AC", [2, 4]),
])
def test_mcp_deck_reports_original_pages(tmp_path, monkeypatch, tool, skip, stop, old, expected, missing):
    pptx = tmp_path / "deck.pptx"
    if old:
        pptx.write_bytes(b"old deck")
    if not expected:
        monkeypatch.setattr(decks, "build_pptx", lambda *a, **kw: pytest.fail("assembled an empty deck"))
    reference = tmp_path / "ref.png"
    Image.new("RGB", (20, 12), "#224466").save(reference)
    calls = []

    def generate(prompt, **kwargs):
        calls.append(prompt)
        if prompt in (skip, stop):
            raise RuntimeError("offline failure")
        path = tmp_path / f"raw-{len(calls)}.png"
        Image.new("RGB", (32, 18), (ord(prompt), 0, 0)).save(path)
        return [str(path)]

    module = decks if tool == "generate_slide_deck" else deck
    monkeypatch.setattr(module, "generate_image", generate)
    monkeypatch.setattr(module, "pool_exhausted_reset",
                        lambda: (True, "RESET") if calls[-1] == stop else (False, None))
    monkeypatch.setattr(deck, "enhance_prompt", lambda prompt, **kw: prompt)
    args = {"prompts": list("ABCD"), "out_pptx": str(pptx), "out_dir": str(tmp_path / "slides")}
    if module is deck:
        args["logo_path" if tool == "branded_deck" else "ref_image"] = str(reference)
    content, = asyncio.run(server.mcp.call_tool(tool, args))
    result = json.loads(content.text)
    assert result["missing_slides"] == missing
    assert result["incomplete"] is bool(missing)
    assert result["generated"] == len(result["image_paths"]) == len(expected)
    assert result["total"] == len(expected) + len(missing) == 4
    assert result["reset_at"] == ("RESET" if stop else None)
    if module is deck:
        assert result["brand_colors"]
    assert calls == list("ABBBCD" if skip else expected + (stop or ""))
    if not expected:
        assert result["path"] is None
        if old:
            assert pptx.read_bytes() == b"old deck"
        else:
            assert not pptx.exists()
        return
    assert result["path"] == str(pptx)
    slides = Presentation(pptx).slides
    for slide, path, prompt in zip(slides, result["image_paths"], expected, strict=True):
        blob = slide.shapes[0].image.blob
        assert blob == Path(path).read_bytes()
        with Image.open(BytesIO(blob)) as image:
            assert image.getpixel((31, 17)) == (ord(prompt), 0, 0)
