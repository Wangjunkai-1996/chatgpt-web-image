"""Resolve image sizes and match them to the ChatGPT web aspect-ratio menu."""
from __future__ import annotations
import math
import re

_ASPECTS = {
    "16:9": (1920, 1080),
    "1:1": (1024, 1024),
    "3:4": (1080, 1440),
    "9:16": (1080, 1920),
    "4:3": (1440, 1080),
}
_RAW = re.compile(r"(\d{2,5})x(\d{2,5})")


def resolve_size(aspect: str) -> str:
    a = aspect.strip().lower().replace(" ", "")
    if a in _ASPECTS:
        width, height = _ASPECTS[a]
        return f"{width}x{height}"
    match = _RAW.fullmatch(a)
    if match and min(map(int, match.groups())) > 0:
        return a
    raise ValueError(f"unknown aspect {aspect!r}; use one of {list(_ASPECTS)} or WxH")


def web_aspect(size: str) -> str:
    """Choose the closest web preset by proportional difference in width/height."""
    width, height = map(int, size.split("x"))
    ratio = width / height

    def distance(aspect: str) -> float:
        w, h = _ASPECTS[aspect]
        return abs(math.log(ratio / (w / h)))

    return min(_ASPECTS, key=distance)
