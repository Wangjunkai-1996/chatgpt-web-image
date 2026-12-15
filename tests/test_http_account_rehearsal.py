"""Exercise the rehearsal and all Uvicorn account modes with synthetic data."""
from contextlib import closing
from hashlib import sha256
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from cgimg.http_account_cutover import authorize_cutover
from cgimg.http_release import ReleaseGate
from cgimg.http_sqlite_ledger import LedgerIdentity, SqliteLedger
from cgimg.http_sqlite_snapshot_verify import frozen_state_sha256


def _rehearsal(*args):
    result = subprocess.run([sys.executable, "-m", "cgimg.http_account_rehearsal", *map(str, args)],
                            capture_output=True, text=True, timeout=5)
    return result.returncode, json.loads(result.stdout)


def _request(server, key, route, body=None):
    req = Request(server + route, body, {"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        response = urlopen(req, timeout=0.5)
    except HTTPError as exc:
        response = exc
    with response:
        return response.status, json.load(response)


def _assert_service(env, key, *, readonly):
    with closing(socket.socket()) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        server = f"http://127.0.0.1:{listener.getsockname()[1]}"
        with subprocess.Popen([sys.executable, "-m", "uvicorn", "cgimg.http_api:application", "--factory",
                               "--fd", str(listener.fileno()), "--log-level", "warning"],
                              pass_fds=(listener.fileno(),), env=env, stderr=subprocess.PIPE) as proc:
            try:
                deadline = time.monotonic() + 5
                while True:
                    try:
                        assert _request(server, key, "/healthz")[0] == 200
                        break
                    except OSError:
                        if proc.poll() is not None:
                            raise AssertionError(proc.stderr.read().decode())
                        if time.monotonic() >= deadline:
                            raise
                assert _request(server, key, "/v2/models")[0] == 200
                status, response = _request(server, key, "/readyz")
                if readonly:
                    assert status == 503 and response["error"]["code"] == "service_maintenance"
                    status, response = _request(server, key, "/v2/images/generations", b'{"prompt":"synthetic"}')
                    assert status == 503 and response["error"]["code"] == "service_maintenance"
                else:
                    assert status == 200 and response["accounts"] == 1
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        assert proc.wait(timeout=5) in (0, -15)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
                        raise


def _exercise_account_modes(tmp_path):
    source = tmp_path / "auth.json"
    source.write_text(json.dumps({"version": 2, "accounts": [
        {"_cgimg_http_id": "synthetic-id", "access_token": "synthetic-credential"},
    ]}))
    original = source.read_bytes()
    assert _rehearsal("preflight", source)[0] == 0
    stage = tmp_path / "rehearsal"
    args = ("round-trip", source, stage, "--sha256", sha256(original).hexdigest(), "--batch", "synthetic")
    assert _rehearsal(*args[:-3], "0" * 64, *args[-2:])[1]["blockers"] == ["snapshot_digest_mismatch"]
    stage.rmdir()
    code, report = _rehearsal(*args)
    assert code == 0 and report["ready"]
    assert "synthetic-credential" not in json.dumps(report)
    assert _rehearsal(*args)[1]["blockers"] == ["rehearsal_directory_exists"]

    key, key_path = "only-a-synthetic-gateway-key", tmp_path / "api-key"
    key_path.write_text(key)
    env = {name: val for name, val in os.environ.items() if not name.startswith("CGIMG_")}
    env.update(CGIMG_API_KEY_FILE=str(key_path), CGIMG_HTTP_ACCOUNT_DIR=str(tmp_path),
               CGIMG_HTTP_MAINTENANCE_ENABLED="0")
    _assert_service(env, key, readonly=False)
    candidate = stage / "candidate" / "accounts.sqlite3"
    initial_digest = sha256(candidate.read_bytes()).hexdigest()
    env.update(CGIMG_HTTP_ACCOUNT_BACKEND="sqlite-readonly", CGIMG_HTTP_SQLITE_DIR=str(candidate.parent),
               CGIMG_HTTP_SQLITE_LEDGER_ID=report["imported"]["ledger_id"], CGIMG_HTTP_SQLITE_BATCH_ID="synthetic")
    _assert_service(env, key, readonly=True)
    assert sha256(candidate.read_bytes()).hexdigest() == initial_digest

    permit = tmp_path / "release" / "state.json"
    permit.parent.mkdir(mode=0o700)
    gate = ReleaseGate(permit, source)
    with gate.instance():
        gate.transition("running", initialize=True)
        frozen = gate.transition("frozen", revision=gate.transition("draining"))
    identity = LedgerIdentity(report["imported"]["ledger_id"], "synthetic")
    ledger = SqliteLedger.open_readonly(candidate.parent, identity)
    digest = frozen_state_sha256(ledger)
    authorize_cutover(source, candidate.parent, identity, permit, expected_frozen_revision=frozen,
                      expected_sha256=sha256(original).hexdigest(), expected_state_sha256=digest)
    env.update(CGIMG_HTTP_ACCOUNT_BACKEND="sqlite", CGIMG_HTTP_RELEASE_STATE=str(permit))
    _assert_service(env, key, readonly=False)
    assert frozen_state_sha256(ledger) == digest
    assert source.read_bytes() == original


def test_round_trip_and_start_all_account_modes():
    # Release control binds an AF_UNIX socket, whose path has a small OS limit.
    with TemporaryDirectory(prefix="cgimg-image-", dir="/tmp") as directory:
        _exercise_account_modes(Path(directory))


def test_service_check_fails_when_shutdown_needs_sigkill(monkeypatch):
    from contextlib import nullcontext
    from unittest.mock import Mock

    import pytest

    listener = Mock()
    listener.getsockname.return_value = ("127.0.0.1", 12345)
    proc = Mock()
    proc.poll.return_value = None
    proc.wait.side_effect = [subprocess.TimeoutExpired("uvicorn", 5), -9]
    monkeypatch.setattr(socket, "socket", lambda: listener)
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: nullcontext(proc))
    monkeypatch.setitem(globals(), "_request", lambda *args: (200, {"accounts": 1}))

    with pytest.raises(subprocess.TimeoutExpired):
        _assert_service({}, "synthetic-key", readonly=False)

    proc.terminate.assert_called_once_with()
    proc.kill.assert_called_once_with()
    assert proc.wait.call_count == 2


if __name__ == "__main__":
    test_round_trip_and_start_all_account_modes()
    print(json.dumps({"json": "passed", "sqlite_readonly": "passed", "sqlite_writer": "passed"}))
