"""Assemble a plain multi-slide PPTX: one generated image per prompt.

The non-branded counterpart of branding/deck.py. Shared by the MCP
`generate_slide_deck` tool and the CLI `deck` command (single source of truth).

When the account pool runs out of image quota mid-deck, generation STOPS and the
PPTX is assembled from the slides finished so far (decision #6): the result is
marked `incomplete` with how many slides were done and when quota resets. A
non-quota failure (e.g. content policy) still raises, as before.
"""
from __future__ import annotations

import os
import sys

from cgimg.engine.generate import generate_image, pool_exhausted_reset
from cgimg.engine.image_output import LocalImageError
from cgimg.ppt.builder import build_pptx, slide_dimensions
from cgimg.super_resolution import SuperResolutionError
from cgimg.types import DECK_THINKING, Style, Thinking


def finish_deck(slides: dict[int, str], out_pptx: str, aspect: str, total: int,
                reset_at: str | None, extra: dict | None = None) -> dict:
    """Assemble successful images in prompt order and report missing 1-based positions."""
    images = list(slides.values())
    missing = [i for i in range(1, total + 1) if i not in slides]
    deck = build_pptx(images, out_pptx, aspect=aspect) if images else None
    result = {
        "path": deck,
        "image_paths": images,
        "incomplete": bool(missing),
        "missing_slides": missing,
        "generated": len(images),
        "total": total,
        "reset_at": reset_at,
    }
    if extra:
        result.update(extra)
    return result


def build_slide_deck(
    prompts: list[str],
    *,
    aspect: str = "16:9",
    out_pptx: str = "deck.pptx",
    out_dir: str = "out",
    enhance: bool = True,
    style: Style = "slide",
    brand_colors: list[str] | None = None,
    reserve_corner: str | None = None,
    thinking: Thinking = DECK_THINKING,
    model: str | None = None,
    name_prefix: str = "s",
    upscale: bool = False,
) -> dict:
    """Generate one image per prompt, name them `<prefix>NN.png`, assemble a PPTX.

    Returns {path, image_paths, incomplete, missing_slides, generated, total, reset_at}. Each
    prompt is the content of one slide. See generate_image for the meaning of
    style / brand_colors / reserve_corner / thinking / model (all forwarded per slide).
    """
    if not prompts:
        raise ValueError("no prompts provided")
    slide_dimensions(aspect)
    os.makedirs(out_dir, exist_ok=True)

    slides: dict[int, str] = {}
    total = len(prompts)
    reset_at: str | None = None
    for i, prompt in enumerate(prompts, 1):
        print(f"[slide_deck] slide {i}/{total}", file=sys.stderr)
        try:
            paths = generate_image(
                prompt, aspect=aspect, n=1, out_dir=out_dir, enhance=enhance, style=style,
                brand_colors=brand_colors, reserve_corner=reserve_corner, thinking=thinking,
                model=model, upscale=upscale,
            )
        except (SuperResolutionError, LocalImageError):
            raise
        except Exception:
            exhausted, reset_at = pool_exhausted_reset()
            if exhausted:
                print(f"[slide_deck] out of image quota at slide {i}/{total}; stopping.",
                      file=sys.stderr)
                break
            raise  # non-quota failure -> unchanged behaviour
        # Rename the auto-named output to a stable, ordered slide name.
        dst = os.path.join(out_dir, f"{name_prefix}{i:02d}.png")
        src = paths[0]
        if os.path.abspath(src) != os.path.abspath(dst):
            os.replace(src, dst)
        slides[i] = dst

    return finish_deck(slides, out_pptx, aspect, total, reset_at)
