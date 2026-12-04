"""Real process locks, without upstream requests or neural inference."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import multiprocessing
import os
from pathlib import Path
import time

import pytest

from cgimg import http_upscale_slots as slots
from cgimg import http_generate, http_image_output, super_resolution
from cgimg.http_api import ImageRequest
from cgimg.http_dispatch import Dispatcher
from cgimg.http_image_trace import WORKER_DEADLINE_ENV
from cgimg.super_resolution import SuperResolutionError


def hold_slot(directory, limit, connection):
    slots._LOCK_DIR = Path(directory)
    os.environ["CGIMG_UPSCALE_CONCURRENCY"] = str(limit)
    with slots.inference_slot():
        connection.send("entered")
        if not connection.poll(10):
            raise RuntimeError("test did not release inference")
        connection.recv()


@pytest.fixture
def spawn():
    context = multiprocessing.get_context("spawn")
    workers = []

    def start(directory, limit):
        parent, child = context.Pipe()
        worker = context.Process(target=hold_slot, args=(str(directory), limit, child))
        worker.start()
        child.close()
        workers.append((worker, parent))
        return worker, parent

    yield start
    for worker, connection in workers:
        try:
            connection.send("release")
        except (BrokenPipeError, OSError):
            pass
        worker.join(timeout=5)
        if worker.is_alive():
            worker.kill()
            worker.join(timeout=5)
        connection.close()


@pytest.mark.parametrize("limit", [1, 2, 4])
def test_process_limit_and_killed_owner_release(tmp_path, limit, spawn):
    running = [spawn(tmp_path, limit) for _ in range(limit)]
    for _, connection in running:
        assert connection.poll(5) and connection.recv() == "entered"
    _, waiting = spawn(tmp_path, limit)
    assert not waiting.poll(0.15)
    victim = running[0][0]
    victim.kill()
    victim.join(timeout=5)
    assert waiting.poll(5) and waiting.recv() == "entered"


def test_killed_waiter_releases_entry_gate(tmp_path, spawn):
    _, first = spawn(tmp_path, 1)
    assert first.poll(5) and first.recv() == "entered"
    waiter, _ = spawn(tmp_path, 1)
    with (tmp_path / "entry.lock").open("a+b") as gate:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(gate, fcntl.LOCK_UN)
            except BlockingIOError:
                break
            time.sleep(0.01)
        else:
            pytest.fail("waiting worker did not acquire the entry gate")
    _, following = spawn(tmp_path, 1)
    waiter.kill()
    waiter.join(timeout=5)
    first.send("release")
    assert following.poll(5) and following.recv() == "entered"


def test_deadline_and_exception_leave_stable_slots_reusable(monkeypatch, tmp_path):
    monkeypatch.setattr(slots, "_LOCK_DIR", tmp_path)
    monkeypatch.setenv("CGIMG_UPSCALE_CONCURRENCY", "1")
    with slots.inference_slot():
        inode = (tmp_path / "slot-0.lock").stat().st_ino
        monkeypatch.setenv(WORKER_DEADLINE_ENV, str(time.monotonic() + 0.1))
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(lambda: slots.inference_slot().__enter__())
            with pytest.raises(SuperResolutionError, match="deadline"):
                future.result(timeout=2)
    monkeypatch.delenv(WORKER_DEADLINE_ENV)
    with pytest.raises(RuntimeError, match="inference failed"):
        with slots.inference_slot():
            raise RuntimeError("inference failed")
    with slots.inference_slot():
        assert (tmp_path / "slot-0.lock").stat().st_ino == inode


@pytest.mark.parametrize("name,value", [
    ("CGIMG_UPSCALE_CONCURRENCY", "0"), ("CGIMG_UPSCALE_CONCURRENCY", "5"),
    ("CGIMG_UPSCALE_CONCURRENCY", "bad"),
    ("CGIMG_UPSCALE_THREADS", "0"), ("CGIMG_UPSCALE_THREADS", "3"),
    ("CGIMG_UPSCALE_THREADS", "bad"),
])
def test_invalid_settings_rejected_before_starting_workers(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError):
        Dispatcher()


@pytest.mark.parametrize("failing", [False, True])
def test_inference_session_released_inside_slot_on_success_or_error(monkeypatch, tmp_path, failing):
    from PIL import Image

    monkeypatch.setattr(slots, "_LOCK_DIR", tmp_path)
    monkeypatch.setenv("CGIMG_UPSCALE_CONCURRENCY", "1")
    released = []

    def upscale(image, size):
        if failing:
            raise SuperResolutionError("inference failed")
        return image.resize(size)

    def release():
        with (tmp_path / "slot-0.lock").open("a+b") as lock:
            with pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        released.append(True)

    monkeypatch.setattr(super_resolution, "upscale_to_fit", upscale)
    monkeypatch.setattr(super_resolution, "release_upscale_session", release)
    source = Image.new("RGB", (4, 4))
    if failing:
        with pytest.raises(SuperResolutionError, match="inference failed"):
            http_image_output._fit_static_image(source, (8, 8), "PNG", True)
    else:
        assert http_image_output._fit_static_image(source, (8, 8), "PNG", True).size == (8, 8)
    assert released == [True]
    with slots.inference_slot():
        pass


def test_explicit_preflight_releases_session_and_slot_before_upstream(monkeypatch, tmp_path):
    monkeypatch.setattr(slots, "_LOCK_DIR", tmp_path)
    monkeypatch.setenv("CGIMG_UPSCALE_CONCURRENCY", "1")
    events = []
    monkeypatch.setattr(super_resolution, "ensure_upscale_ready", lambda: events.append("validated"))
    monkeypatch.setattr(super_resolution, "release_upscale_session", lambda: events.append("released"))

    def upstream(*args):
        assert events == ["validated", "released"]
        with (tmp_path / "slot-0.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return [{"b64_json": "fixture"}]

    monkeypatch.setattr(http_generate, "_generate_images", upstream)
    assert http_generate.generate_images(ImageRequest(prompt="Draw", upscale=True)) == [{"b64_json": "fixture"}]
