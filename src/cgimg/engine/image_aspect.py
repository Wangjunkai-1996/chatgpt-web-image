"""Pass the requested composition to the ChatGPT web aspect-ratio picker."""
from dataclasses import replace
from functools import wraps

from cgimg.sizes import web_aspect
import cgimg._vendor_path  # noqa: F401
from services.protocol import conversation


def install_web_image_aspect() -> None:
    stream = conversation.stream_image_outputs
    if getattr(stream, "_cgimg_web_aspect", False):
        return

    @wraps(stream)
    def stream_with_aspect(backend, request, index=1, total=1):
        if not request.size:
            yield from stream(backend, request, index, total)
            return

        aspect = web_aspect(request.size)
        post = backend.session.post

        def post_with_aspect(url, **kwargs):
            if url == backend.base_url + "/backend-api/f/conversation":
                for message in kwargs["json"]["messages"]:
                    if message["author"]["role"] == "user":
                        settings = message["metadata"].setdefault("image_generation_settings", {})
                        settings.update(aspect_ratio=aspect, image_count=1)
            return post(url, **kwargs)

        # Each image job owns its backend. Keep the caller's size for local output
        # fitting while omitting the vendor's extra pixel instruction in the prompt.
        backend.session.post = post_with_aspect
        try:
            yield from stream(backend, replace(request, size=None), index, total)
        finally:
            backend.session.post = post

    stream_with_aspect._cgimg_web_aspect = True
    conversation.stream_image_outputs = stream_with_aspect
