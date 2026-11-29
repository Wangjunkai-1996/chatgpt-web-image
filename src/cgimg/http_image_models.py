"""Recognized image requests, implemented web models, and local resource limits."""
from typing import Literal, get_args


ImageModel = Literal[
    "gpt-image-2",
    "gpt-image-2.5-flare", "gpt-image-2.5-sunburst",
    "gpt-image-2.5-flare-2026-09-08", "gpt-image-2.5-sunburst-2026-09-08",
    "gpt-image-2.6-flare", "gpt-image-2.6-sunburst",
]

IMPLEMENTED_WEB_MODELS = get_args(ImageModel)

# Local worker memory limits, not assertions about upstream model capabilities.
MAX_GIF_FRAMES = 64
MAX_GIF_PIXELS = 160_000_000
