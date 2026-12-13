"""Reuse web image uploads while keeping signed transfers and results isolated."""
from contextlib import contextmanager
from pathlib import PurePosixPath
from time import monotonic
from urllib.parse import urlsplit

import cgimg._vendor_path  # noqa: F401
from services.openai_backend_api import OpenAIBackendAPI

_MIME_EXTENSIONS = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}


@contextmanager
def use_edit_uploads(*, deadline=None):
    """Keep upload hooks scoped to one HTTP worker through stream cleanup."""
    original_upload = OpenAIBackendAPI._upload_image
    original_start = OpenAIBackendAPI._start_image_generation
    original_resolve = OpenAIBackendAPI._resolve_image_urls
    original_conversation_resolve = OpenAIBackendAPI.resolve_conversation_image_urls
    original_records = OpenAIBackendAPI._extract_image_tool_records
    original_poll = OpenAIBackendAPI._poll_image_results

    def upload(backend, image, file_name="image.png"):
        prefix, separator, _ = image.partition(",")
        mime = prefix.removeprefix("data:").removesuffix(";base64")
        if not separator or prefix != f"data:{mime};base64" or mime not in _MIME_EXTENSIONS:
            raise ValueError("reference images must be validated image data URIs")
        put = backend.session.put

        def signed_put(url, **kwargs):
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError("invalid signed image upload URL")
            # Session defaults contain the account bearer, including outside managed work.
            kwargs["headers"] = {key: value for key, value in (kwargs.get("headers") or {}).items()
                                 if key.lower() != "authorization"}
            kwargs["headers"]["Authorization"] = ""
            kwargs["allow_redirects"] = False
            started = monotonic()
            transfer_deadline = started + kwargs["timeout"]
            if deadline is not None:
                transfer_deadline = min(transfer_deadline, deadline)
            remaining = transfer_deadline - started
            if remaining < 0.001:
                raise TimeoutError("Reference image upload deadline expired")
            response = put(url, **{**kwargs, "timeout": remaining})
            if response.status_code == 500 and not response.headers.get("Retry-After"):
                remaining = transfer_deadline - monotonic()
                if remaining >= 0.001:
                    # The same bytes replace the same block blob before any image submission.
                    return put(url, **{**kwargs, "timeout": remaining})
            return response

        backend.session.put = signed_put
        try:
            uploaded = original_upload(backend, image, str(PurePosixPath(file_name).with_suffix(_MIME_EXTENSIONS[mime])))
        finally:
            backend.session.put = put
        excluded = getattr(backend, "_cgimg_reference_ids", set())
        excluded.add(uploaded["file_id"])
        backend._cgimg_reference_ids = excluded
        return uploaded

    def start(backend, prompt, requirements, conduit_token, model, references=None):
        post = backend.session.post

        def submit(url, **kwargs):
            if urlsplit(url).path == "/backend-api/f/conversation":
                for message in kwargs.get("json", {}).get("messages", []):
                    metadata = message.get("metadata", {})
                    for attachment in metadata.get("attachments", []):
                        attachment["mime_type"] = attachment.pop("mimeType", attachment.get("mime_type"))
                    by_id = {item["file_id"]: item for item in references or []}
                    for part in message.get("content", {}).get("parts", []):
                        if isinstance(part, dict):
                            reference = by_id.get(str(part.get("asset_pointer", "")).removeprefix("file-service://"))
                            if reference:
                                part["mime_type"] = reference["mime_type"]
            return post(url, **kwargs)

        backend.session.post = submit
        try:
            return original_start(backend, prompt, requirements, conduit_token, model, references)
        finally:
            backend.session.post = post

    def output_ids(backend, file_ids, sediment_ids):
        excluded = getattr(backend, "_cgimg_reference_ids", set())
        return ([item for item in file_ids if item not in excluded],
                [item for item in sediment_ids if item not in excluded])

    def resolve(backend, conversation_id, file_ids, sediment_ids):
        return original_resolve(backend, conversation_id, *output_ids(backend, file_ids, sediment_ids))

    def conversation_resolve(backend, conversation_id, file_ids, sediment_ids, *args, **kwargs):
        return original_conversation_resolve(backend, conversation_id,
                                             *output_ids(backend, file_ids, sediment_ids), *args, **kwargs)

    def records(backend, data):
        filtered = []
        for record in original_records(backend, data):
            files, sediments = output_ids(backend, record["file_ids"], record["sediment_ids"])
            if files or sediments:
                filtered.append({**record, "file_ids": files, "sediment_ids": sediments})
        return filtered

    def poll(backend, conversation_id, timeout_secs=120.0, initial_file_ids=None, initial_sediment_ids=None):
        return original_poll(backend, conversation_id, timeout_secs,
                             *output_ids(backend, initial_file_ids or [], initial_sediment_ids or []))

    # ponytail: process-wide hooks match the dispatcher's one-job worker process.
    OpenAIBackendAPI._upload_image = upload
    OpenAIBackendAPI._start_image_generation = start
    OpenAIBackendAPI._resolve_image_urls = resolve
    OpenAIBackendAPI.resolve_conversation_image_urls = conversation_resolve
    OpenAIBackendAPI._extract_image_tool_records = records
    OpenAIBackendAPI._poll_image_results = poll
    try:
        yield
    finally:
        OpenAIBackendAPI._upload_image = original_upload
        OpenAIBackendAPI._start_image_generation = original_start
        OpenAIBackendAPI._resolve_image_urls = original_resolve
        OpenAIBackendAPI.resolve_conversation_image_urls = original_conversation_resolve
        OpenAIBackendAPI._extract_image_tool_records = original_records
        OpenAIBackendAPI._poll_image_results = original_poll
