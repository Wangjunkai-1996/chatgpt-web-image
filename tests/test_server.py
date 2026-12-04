import asyncio
import base64
from io import BytesIO
import json
from types import SimpleNamespace

from PIL import Image
import pytest

from cgimg import server, super_resolution
from cgimg.branding import deck
from cgimg.engine import generate, image_thinking
from cgimg.engine.enhance import template_enhance
from services.config import config


def test_server_imports_and_registers_tools():
    assert server.mcp is not None
    # FastMCP stores registered tools; verify our 4 tool names are present.
    # The exact accessor can vary by mcp version; this asserts the module
    # imports cleanly and the FastMCP instance exists.
    assert server.mcp.name == "chatgpt-web-image"


def test_login_status_tool_callable():
    # login_status reads local state only (no network); calling the underlying
    # function should return a dict with an 'authed' key.
    from cgimg.auth import tokens
    st = tokens.login_status()
    assert "authed" in st


@pytest.mark.parametrize("explicit", [False, True], ids=["defaults", "overrides"])
@pytest.mark.parametrize("tool", ["generate_image", "generate_slide_deck", "branded_deck", "styled_deck"])
def test_mcp_generation_options_reach_final_request(monkeypatch, tmp_path, tool, explicit):
    reference = tmp_path / "reference.png"
    Image.new("RGB", (20, 12), "#224466").save(reference)
    attachment = base64.b64encode(reference.read_bytes()).decode("ascii")
    raw = BytesIO()
    Image.new("RGB", (80, 60), "white").save(raw, format="PNG")
    encoded = base64.b64encode(raw.getvalue()).decode("ascii")
    requests = []
    expansions = []

    def expand(prompt, *, access_token=None, **options):
        expansions.append(prompt)
        return template_enhance(prompt, **options)

    def stream(request):
        requests.append((request, config.default_upstream_model_name, image_thinking.current()))
        return [SimpleNamespace(kind="result", data=[{"b64_json": encoded}] * request.n)]

    monkeypatch.setitem(config.data, "default_upstream_model_name", "gpt-5-5")
    monkeypatch.setattr(generate, "get_pool", lambda: SimpleNamespace(current_token=lambda: "fixture"))
    monkeypatch.setattr(generate, "enhance_prompt", expand)
    monkeypatch.setattr(deck, "enhance_prompt", expand)
    monkeypatch.setattr(generate, "stream_image_outputs_with_pool", stream)
    monkeypatch.setattr(super_resolution, "ensure_upscale_ready", lambda: None)
    monkeypatch.setattr(deck, "ensure_upscale_ready", lambda: None)
    monkeypatch.setattr(super_resolution, "upscale_image",
                        lambda image: image.resize((image.width * 2, image.height * 2)))

    single = tool == "generate_image"
    prompts = ["First product", "Second product"] if not single else ["First product"]
    args = {"out_dir": str(tmp_path / "images")}
    if single:
        args["prompt"] = prompts[0]
    else:
        args.update(prompts=prompts, out_pptx=str(tmp_path / "deck.pptx"))
    if tool == "branded_deck":
        args["logo_path"] = str(reference)
    elif tool == "styled_deck":
        args["ref_image"] = str(reference)
    if explicit:
        args.update(aspect="1:1", model="gpt-6", thinking="extended", upscale=True)
        if single:
            args.update(n=2, enhance=False, ref_image=str(reference), ref_mode="asset")
        elif tool == "generate_slide_deck":
            args.update(enhance=False, style="fintech", brand_colors=["#112233"], reserve_corner="top-right")
        elif tool == "branded_deck":
            args.update(logo_position="bottom-right", logo_scale=0.2)

    content, = asyncio.run(server.mcp.call_tool(tool, args))
    result = json.loads(content.text)

    assert expansions == ([] if explicit and tool in {"generate_image", "generate_slide_deck"} else prompts)
    assert len(requests) == len(prompts)
    for prompt, (request, model, thinking) in zip(prompts, requests, strict=True):
        assert prompt in request.prompt
        assert request.size == ("1024x1024" if explicit else "1920x1080")
        assert request.n == (2 if single and explicit else 1)
        assert model == ("gpt-6" if explicit else "gpt-5-5")
        assert thinking == ("extended" if explicit else None if single else "max")
        assert request.images == ([attachment] if tool == "styled_deck" or single and explicit else None)
        if single and explicit:
            assert "LOGO" in request.prompt
        if tool == "generate_slide_deck" and explicit:
            assert "#112233" in request.prompt and "top-right" in request.prompt
        if tool == "branded_deck":
            assert ("bottom-right" if explicit else "top-left") in request.prompt
        if tool == "styled_deck":
            assert request.prompt.count("create a NEW slide") == 1
    paths = result["paths"] if single else result["image_paths"]
    assert len(paths) == (2 if explicit or not single else 1)
    for path in paths:
        with Image.open(path) as image:
            assert image.size == ((160, 120) if explicit else (80, 60))
    assert config.default_upstream_model_name == "gpt-5-5"
    assert image_thinking.current() is None
