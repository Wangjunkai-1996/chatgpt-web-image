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
    "3:2": (1536, 1024),
    "2:3": (1024, 1536),
}

# HTTP delivery presets. Only _ASPECTS can be sent as web ratio settings.
HTTP_SIZE_PRESETS = {
    "4:5": "1600x2000",
    "5:4": "2000x1600",
    "5:7": "1600x2240",
    "7:5": "2240x1600",
    "5:8": "1280x2048",
    "8:5": "2048x1280",
    "10:16": "1280x2048",
    "16:10": "2048x1280",
    "1:2": "1024x2048",
    "2:1": "2048x1024",
    "9:21": "864x2016",
    "21:9": "2016x864",
    "3:7": "864x2016",
    "7:3": "2016x864",
    "2:5": "960x2400",
    "5:2": "2400x960",
    "1:3": "672x2016",
    "3:1": "2016x672",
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


def has_web_aspect(width: int, height: int) -> bool:
    """Check whether the requested dimensions exactly match a known web aspect."""
    return any(width * h == height * w for w, h in _ASPECTS.values())


def web_aspect(size: str) -> str:
    """Choose the closest web preset by proportional difference in width/height."""
    width, height = map(int, size.split("x"))
    ratio = width / height

    def distance(aspect: str) -> float:
        w, h = _ASPECTS[aspect]
        return abs(math.log(ratio / (w / h)))

    return min(_ASPECTS, key=distance)
