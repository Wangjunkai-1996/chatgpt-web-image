"""Bound local inference across HTTP worker processes without holding up generation."""
from contextlib import contextmanager, ExitStack
import fcntl
import os
from pathlib import Path
import time

from cgimg import http_diagnostics as diag
from cgimg.http_image_trace import WORKER_DEADLINE_ENV
from cgimg.super_resolution import SuperResolutionError

_LOCK_DIR = Path("/tmp/cgimg-upscale-slots")


def concurrency() -> int:
    value = int(os.environ.get("CGIMG_UPSCALE_CONCURRENCY", "2"))
    if not 1 <= value <= 4:
        raise ValueError("CGIMG_UPSCALE_CONCURRENCY must be between 1 and 4")
    return value


@contextmanager
def inference_slot(trace=None):
    """Keep stable inodes; the kernel releases every lock on worker exit/kill."""
    limit = concurrency()
    deadline = getattr(trace, "deadline", None)
    if deadline is None and (raw := os.environ.get(WORKER_DEADLINE_ENV)):
        deadline = float(raw)
    _LOCK_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    with ExitStack() as opened:
        gate = opened.enter_context((_LOCK_DIR / "entry.lock").open("a+b"))
        slots = [opened.enter_context((_LOCK_DIR / f"slot-{index}.lock").open("a+b"))
                 for index in range(limit)]
        with diag.measure(trace, "upscale_wait"):
            acquired_gate = False
            while True:
                if deadline is not None and time.monotonic() >= deadline:
                    raise SuperResolutionError("Local AI upscaling deadline exceeded")
                if not acquired_gate:
                    try:
                        fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        acquired_gate = True
                    except BlockingIOError:
                        pass
                if acquired_gate:
                    # Keep the entry gate while awaiting any slot so newcomers
                    # cannot repeatedly overtake an admitted waiter. Not strict FIFO.
                    for slot in slots:
                        try:
                            fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            continue
                    else:
                        time.sleep(0.025)
                        continue
                    break
                time.sleep(0.025)
        fcntl.flock(gate, fcntl.LOCK_UN)
        yield
