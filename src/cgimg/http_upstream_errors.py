"""Classify typed upstream failures without inspecting messages or response bodies."""
from http.client import IncompleteRead
import json

from curl_cffi import CurlECode
from curl_cffi.requests import exceptions as curl

import cgimg._vendor_path  # noqa: F401
from services.openai_backend_api import ImagePollTimeoutError, ImageStreamHardTimeoutError
from utils.helper import UpstreamHTTPError


RECOVERY_READ_ERRORS = {
    "upstream_timeout", "upstream_connection_error", "upstream_stream_error",
    "upstream_response_invalid", "upstream_transport_error",
}


def transport_code(exc, fallback="worker_failed"):
    error_type = type(exc)
    # curl_cffi's streaming worker sometimes returns the base exception with
    # only a numeric curl code. Never inspect its potentially sensitive text.
    if error_type is curl.RequestException:
        if exc.code == CurlECode.HTTP2_STREAM:
            return "upstream_stream_error"
        error_type = curl.code2error(exc.code, "")
    if issubclass(error_type, (TimeoutError, curl.Timeout, ImagePollTimeoutError, ImageStreamHardTimeoutError)):
        return "upstream_timeout"
    if issubclass(error_type, (ConnectionError, curl.ConnectionError, curl.ProxyError)):
        return "upstream_connection_error"
    if issubclass(error_type, (IncompleteRead, curl.IncompleteRead, curl.ChunkedEncodingError)):
        return "upstream_stream_error"
    if isinstance(exc, UpstreamHTTPError):
        return "upstream_http_error"
    if isinstance(exc, json.JSONDecodeError):
        return "upstream_response_invalid"
    if isinstance(exc, curl.RequestException):
        return "upstream_transport_error"
    return fallback
