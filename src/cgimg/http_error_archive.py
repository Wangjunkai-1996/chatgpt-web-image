"""Request-local history, flushed to the private error log at the first incident."""
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
import logging
from threading import Lock
from uuid import uuid4

error_log = logging.getLogger("cgimg.image_errors")
error_log.propagate = False
error_log.setLevel(logging.INFO)
current_case = ContextVar("image_error_case", default=None)


@contextmanager
def bind_case(case):
    token = current_case.set(case)
    try:
        yield
    finally:
        current_case.reset(token)


def is_incident(row):
    event = row["event"]
    if event == "image_request_result":
        return row.get("outcome") in ("failed", "partial")
    if event == "image_worker_timing":
        return row.get("outcome") != "success"
    if event == "image_edit_upload_timing":
        return row.get("outcome") == "failed"
    return bool(row.get("stop_reason")) or event in (
        "image_worker_failure", "image_worker_settlement_failed",
        "image_admission_rejected", "image_admission_reselection", "image_poll_retry",
    )


class ImageCase:
    def __init__(self):
        self.id = uuid4().hex
        self.model = None
        self.lock = Lock()
        # Only sanitized, serialized events; never hold a request or image here.
        self.pending = deque(maxlen=64)

    def collect(self, row, line):
        with self.lock:
            if self.pending is not None:
                if not is_incident(row):
                    self.pending.append(line)
                    return
                for earlier in self.pending:
                    error_log.info("%s", earlier)
                self.pending = None
            error_log.info("%s", line)
