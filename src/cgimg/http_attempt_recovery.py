"""Look up a late image from a retained managed generation lease."""
import base64
import json
import time
from urllib.parse import urlsplit

from cgimg import http_image_attempts as attempts
from cgimg.http_image_output import checked_image
from cgimg.http_image_poll import recovery_image_ids
from cgimg.http_managed_lease import Work, recovery_access_token, recovery_binding
from cgimg.http_upstream_transport import install_hooks
from cgimg.http_web_gif import download_bounded_images


def checkpoint(work, binding):
    identifier, token, stream, target_size = binding
    locator = {
        "work": {key: getattr(work, key) for key in Work.__dataclass_fields__},
        "conversation": work.stream_conversation_id,
        "message": work.submitted_message_id,
        "stream": stream,
    }
    if target_size is not None:
        locator["target_size"] = target_size
    try:
        attempts.record_locator(identifier, token, locator)
    except attempts.Unavailable:
        # The original worker may still return an image in its existing window.
        pass


def recover(identifier):
    import cgimg._vendor_path  # noqa: F401
    from services.openai_backend_api import ImageContentPolicyError, OpenAIBackendAPI
    from cgimg.http_image_trace import ImageResultError

    claimed = attempts.claim_recheck(identifier)
    if claimed is None:
        return
    token, locator = claimed
    state, data = "ready", None
    try:
        work = Work(**locator["work"])
        access = recovery_access_token(work)
        if not access:
            return
        work.image_recovery_deadline = time.monotonic() + 3
        conversation = locator["conversation"]
        backend = install_hooks(OpenAIBackendAPI(access_token=access), work, read_only=True)
        try:
            document = backend._get_conversation(conversation)
            files, sediments = recovery_image_ids(backend, document, conversation, locator["message"], strict_tool=True)
            if len(files) + len(sediments) != 1:
                return
            urls = backend.resolve_conversation_image_urls(conversation, files, sediments, poll=False)
            if not urls or not _trusted_download(urls[0]):
                return
            images = download_bounded_images(backend, urls[:1])
            if not images or time.monotonic() >= work.image_recovery_deadline:
                return
            item = {}
            target_size = locator.get("target_size")
            item["b64_json"] = checked_image(
                base64.b64encode(images[0]).decode("ascii"), "png", convert_static=True,
                target_size=tuple(target_size) if target_size is not None else None,
                output_metadata=item if locator["stream"] else None,
            )
            data = [item]
        finally:
            backend.close()
    except (ImageContentPolicyError, ImageResultError):
        state = "failed"
    except Exception:
        # Cancelled/replaced bindings, transport failures and invalid downloads
        # supply no terminal evidence. Never include private URLs in a response.
        return
    with recovery_binding(work) as current:
        if current == access:
            attempts.finish(identifier, token, state, data)


def _trusted_download(url):
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    return (parsed.scheme == "https" and parsed.port in (None, 443) and not parsed.username
            and not parsed.password and host.endswith(".oaiusercontent.com"))


def worker_binding(value):
    if value:
        identifier, token, stream, target_size = json.loads(value)
        return identifier, token, stream, target_size
