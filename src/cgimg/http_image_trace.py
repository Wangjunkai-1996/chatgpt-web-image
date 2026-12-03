"""Validated Sub2API request IDs for private image diagnostics."""
import re

REQUEST_ID_HEADER = "X-KKai-Image-Request-Id"
_UUID = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}", re.I | re.ASCII)


def request_id(value):
    if isinstance(value, str) and len(value) == 36 and _UUID.fullmatch(value):
        return value.lower()
    return None
