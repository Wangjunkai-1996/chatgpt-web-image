"""Shared argparse options for the image-generating cgimg subcommands."""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import get_args

from cgimg.types import Thinking


PPTX_ASPECT_HELP = "slide ratio (16:9, 1:1, 3:4, or 9:16)"
IMAGE_ASPECT_HELP = (
    "web composition ratio (16:9, 1:1, 3:4, 4:3, 9:16, 3:2, 2:3, or closest to WxH, default 16:9). "
    "The web backend determines native pixels."
)


def add_image_args(p: argparse.ArgumentParser, default: str = "auto") -> None:
    """Web generation settings and optional local super-resolution."""
    p.add_argument("--thinking", default=default, choices=list(get_args(Thinking)),
                   help=f"image reasoning effort before drawing (default: {default})")
    p.add_argument("--model", default=None,
                   help="chat model that drives image generation, e.g. gpt-6 or gpt-5-6 "
                        "(default: gpt-5-5); list valid ones with `cgimg models`")
    p.add_argument("--upscale", action="store_true",
                   help="double the generated image dimensions with local AI super-resolution")


def add_upscale_command(sub) -> None:
    p = sub.add_parser("upscale", help="apply local 2x AI super-resolution to an existing image")
    p.add_argument("image", type=Path)
    p.add_argument("--out", type=Path, help="new PNG path (default: <input stem>-2x.png)")
    p.set_defaults(func=_cmd_upscale)


def _cmd_upscale(args: argparse.Namespace) -> int:
    from cgimg.super_resolution import SuperResolutionError
    from cgimg.upscale_file import upscale_file
    destination = args.out or args.image.with_name(args.image.stem + "-2x.png")
    try:
        upscale_file(args.image, destination)
    except (OSError, ValueError, SuperResolutionError) as exc:
        raise SystemExit(f"cgimg upscale: {exc}") from exc
    print(destination)
    return 0


def add_brand_args(p: argparse.ArgumentParser) -> None:
    """--accent / --reserve-corner for slide-styling subcommands."""
    p.add_argument("--accent", default=None,
                   help="brand accent color hex, e.g. #10B981 (applied to bg/accents/text)")
    p.add_argument("--reserve-corner", dest="reserve_corner", default=None,
                   choices=["top-left", "top-right", "bottom-left", "bottom-right"],
                   help="keep this corner clear for a logo you add later; "
                        "the model draws no logo/text there")
