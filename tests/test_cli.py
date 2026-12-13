"""Offline CLI checks for image generation and slide-deck options."""
import base64
from pathlib import Path
from shutil import copyfile
from unittest.mock import Mock

import pytest

from cgimg import cli, super_resolution
from cgimg.branding import deck as branding
from cgimg.engine import decks, generate
from tests.test_ref_modes import engine


def test_deck_parses_and_calls_engine(tmp_path, monkeypatch):
    captured = {}

    def fake_build(prompts, **kw):
        captured["prompts"] = prompts
        captured["kw"] = kw
        return {"path": "deck.pptx", "image_paths": ["s01.png", "s02.png"]}

    monkeypatch.setattr(decks, "build_slide_deck", fake_build)

    rc = cli.main([
        "deck", "--prompts", "Slide A", "Slide B",
        "--style", "slide", "--accent", "#10B981",
        "--reserve-corner", "top-left",
        "--out", str(tmp_path / "d.pptx"),
    ])
    assert rc == 0
    assert captured["prompts"] == ["Slide A", "Slide B"]
    assert captured["kw"]["brand_colors"] == ["#10B981"]
    assert captured["kw"]["reserve_corner"] == "top-left"
    assert captured["kw"]["style"] == "slide"


def test_deck_prompts_file_skips_blank_and_comments(tmp_path, monkeypatch):
    pf = tmp_path / "prompts.txt"
    pf.write_text("# comment\nFirst\n\nSecond\n", encoding="utf-8")
    captured = {}

    monkeypatch.setattr(
        decks, "build_slide_deck",
        lambda prompts, **kw: captured.update(prompts=prompts) or {"path": "d", "image_paths": []},
    )
    cli.main(["deck", "--prompts-file", str(pf), "--out", str(tmp_path / "d.pptx")])
    assert captured["prompts"] == ["First", "Second"]


def test_gen_accent_maps_to_brand_colors(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        generate, "generate_image",
        lambda prompt, **kw: captured.update(kw) or ["x.png"],
    )
    cli.main(["gen", "hello", "--accent", "#123456", "--no-enhance"])
    assert captured["brand_colors"] == ["#123456"]
    assert captured["reserve_corner"] is None
    assert captured["enhance"] is False


@pytest.mark.parametrize("reference,flags,expected_kwargs,rewrites,suffix", [
    (False, [], {}, ["enhance"], None),
    (False, ["--ref-mode", "render"], {"ref_mode": "render"}, ["enhance"], None),
    (True, ["--no-enhance"], {"enhance": False}, [], "Create a NEW image"),
    (True, ["--ref-mode", "architecture", "--style", "slide", "--thinking", "extended",
            "--model", "gpt-6", "--upscale"],
     {"ref_mode": "architecture", "style": "slide", "thinking": "extended",
      "model": "gpt-6", "upscale": True}, [], "Keep the architecture EXACTLY"),
])
def test_gen_cli_reference_and_options_reach_engine(monkeypatch, engine, reference, flags,
                                                     expected_kwargs, rewrites, suffix):
    run = Mock(wraps=generate.generate_image)
    monkeypatch.setattr(generate, "generate_image", run)
    monkeypatch.setattr(super_resolution, "ensure_upscale_ready", lambda: None)
    monkeypatch.setattr(generate, "upscale_file", copyfile)
    ref = engine["ref"] if reference else None
    args = ["gen", "Product photo", "--out", engine["out"], "--aspect", "2048x1024"]
    assert cli.main(args + (["--ref-image", ref] if ref else []) + flags) == 0
    defaults = {"out_dir": engine["out"], "aspect": "2048x1024", "n": 1, "enhance": True,
                "style": "auto", "thinking": "auto", "brand_colors": None, "reserve_corner": None,
                "ref_image": ref, "ref_mode": "style", "model": None, "upscale": False}
    run.assert_called_once_with("Product photo", **(defaults | expected_kwargs))
    request = engine["request"]
    assert request.size == "2048x1024"
    assert engine["rewrites"] == rewrites
    assert request.images == ([base64.b64encode(Path(ref).read_bytes()).decode()] if ref else None)
    if suffix is None:
        assert request.prompt == "ENHANCED"
    else:
        assert request.prompt.startswith("Product photo") and request.prompt.count(suffix) == 1


@pytest.mark.parametrize("command,module,engine_name,source,defaults,extra_flags,overrides", [
    ("deck", decks, "build_slide_deck", [], {"style": "slide", "enhance": True,
                                            "brand_colors": None, "reserve_corner": None},
     ["--style", "fintech", "--no-enhance"], {"style": "fintech", "enhance": False}),
    ("branded", branding, "branded_deck", ["logo with space.png"],
     {"logo_position": "top-left", "logo_scale": 0.15},
     ["--position", "bottom-right", "--scale", "0.25"], {"logo_position": "bottom-right", "logo_scale": 0.25}),
    ("styled", branding, "styled_deck", ["reference with space.png"], {}, [], {}),
])
@pytest.mark.parametrize("explicit", [False, True])
def test_deck_cli_passes_order_and_options(monkeypatch, tmp_path, command, module, engine_name,
                                           source, defaults, extra_flags, overrides, explicit):
    prompts = ["Second title", "First title"]
    engine = Mock(return_value={"path": "deck.pptx", "image_paths": ["slide-one.png", "slide-two.png"]})
    monkeypatch.setattr(module, engine_name, engine)
    options = {"aspect": "16:9", "out_pptx": str(tmp_path / "test.pptx"),
               "out_dir": str(tmp_path / "images"), "thinking": "max", "model": None, "upscale": False} | defaults
    args = [command, *source, "--prompts", *prompts, "--out", options["out_pptx"], "--out-dir", options["out_dir"]]
    if explicit:
        args += ["--aspect", "3:4", "--thinking", "standard", "--model", "gpt-6", "--upscale", *extra_flags]
        options.update(aspect="3:4", thinking="standard", model="gpt-6", upscale=True, **overrides)
    assert cli.main(args) == 0
    engine.assert_called_once_with(*source, prompts, **options)


@pytest.mark.parametrize("command,pages,missing,reset,existing", [
    (command, *case)
    for command in ("deck", "branded", "styled")
    for case in [
        ("ABCD", [], None, False),
        ("AB", [3, 4], "RESET", False),
        ("", [1, 2, 3, 4], "RESET", False),
        ("", [1, 2, 3, 4], "RESET", True),
    ]
] + [
    ("styled", "ACD", [2], None, False),
    ("styled", "AC", [2, 4], "RESET", False),
    ("styled", "AC", None, "RESET", False),  # Older result without page numbers.
])
def test_deck_cli_reports_delivery(monkeypatch, tmp_path, capsys, command, pages, missing, reset, existing):
    module, name, source = {
        "deck": (decks, "build_slide_deck", []),
        "branded": (branding, "branded_deck", ["logo.png"]),
        "styled": (branding, "styled_deck", ["reference.png"]),
    }[command]
    target = tmp_path / "deck.pptx"
    if existing:
        target.write_bytes(b"previous deck")
    images = [f"{page}.png" for page in pages]
    result = {"path": str(target) if pages else None, "image_paths": images, "incomplete": len(pages) < 4,
              "generated": len(pages), "total": 4, "reset_at": reset}
    if missing is not None:
        result["missing_slides"] = missing
    if source:
        result["brand_colors"] = ["#446688", "#FFFFFF"]
    build = Mock(return_value=result)
    monkeypatch.setattr(module, name, build)

    status = cli.main([command, *source, "--prompts", "A", "B", "C", "D", "--out", str(target)])
    output = capsys.readouterr()
    build.assert_called_once()
    if pages:
        assert status == 0
        colors = ["brand_colors: #446688, #FFFFFF"] if source else []
        assert output.out.splitlines() == [f"deck: {target}", *colors, *images]
    else:
        assert status == 1
        assert not output.out
        assert "No PPTX was written" in output.err
        if existing:
            assert target.read_bytes() == b"previous deck"
        else:
            assert not target.exists()
    if len(pages) == 4:
        assert not output.err
        return
    assert f"{len(pages)}/4" in output.err
    assert ("quota resets at RESET" in output.err) == bool(reset)
    if missing:
        assert "missing slides " + ", ".join(map(str, missing)) in output.err
    else:
        assert "missing slides" not in output.err
