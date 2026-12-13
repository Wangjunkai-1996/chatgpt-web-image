"""Offline regression tests for the Bash vendor sync."""
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

from tests.vendor_sync_fixture import (
    assert_retired_cleanup, backup_contents, command_wrapper, fail_retired_cleanup, material, move_wrapper, setup,
)


def test_target_missing_end_of_manifest_leaves_old_checkout(tmp_path):
    state = setup(tmp_path)
    path = state.verbatim[-1]
    target = state.target(missing=(path,))
    before = state.snapshot()
    result = state.run(target)
    assert result.returncode != 0, result.stdout
    assert path in result.stdout
    assert state.snapshot() == before


@pytest.mark.parametrize("change", ["clean", "crlf", "drift", "missing", "interior-cr"])
def test_same_target_checks_working_copy(tmp_path, change):
    state = setup(tmp_path)
    path = state.verbatim[0]
    file = state.vendor / path
    if change == "crlf":
        file.write_bytes(file.read_bytes().replace(b"\n", b"\r\n"))
    elif change == "drift":
        file.write_bytes(material("drift", path))
    elif change == "missing":
        file.unlink()
    elif change == "interior-cr":
        file.write_bytes(file.read_bytes().replace(b"\r interior", b" interior"))
    before = state.snapshot()
    moves = tmp_path / "moves"
    result = state.run(state.old, **move_wrapper(state, SYNC_LOG=str(moves)))
    if change in ("clean", "crlf"):
        assert result.returncode == 0, result.stdout
    else:
        assert result.returncode != 0, result.stdout
        assert path in result.stdout
    assert state.snapshot() == before
    assert not state.managed_moves(moves)


def test_nonregular_target_rejected_before_writing(tmp_path):
    state = setup(tmp_path)
    path = state.verbatim[-1]
    target = state.target(symlink=path)
    before = state.snapshot()
    result = state.run(target)
    assert result.returncode != 0, result.stdout
    assert path in result.stdout
    assert state.snapshot() == before


@pytest.mark.parametrize("pin", [b"# no pin\n\n", b"f" * 40 + b"\n"], ids=["empty", "unreadable"])
def test_invalid_old_pin_does_not_change_checkout(tmp_path, pin):
    state = setup(tmp_path)
    state.target()
    state.rev.write_bytes(pin)
    before = state.snapshot()
    result = state.run()
    assert result.returncode != 0, result.stdout
    assert ("Pinned commit" if b"f" * 40 in pin else "VENDOR_REV") in result.stdout
    assert state.snapshot() == before


def test_normal_update_resolves_annotated_tag_and_writes_pin_last(tmp_path):
    state = setup(tmp_path, omit_first=True)
    target = state.target()
    before = state.snapshot()
    moves = tmp_path / "moves"
    assert state.git("rev-parse", "new-version") != target
    result = state.run(**move_wrapper(state, SYNC_LOG=str(moves)))
    assert result.returncode == 0, result.stdout
    after = state.snapshot()
    assert after == before | {path: material("new", path) for path in state.verbatim} | {
        "VENDOR_REV": state.rev.read_bytes(),
    }
    assert state.rev.read_text().splitlines()[-1] == target
    assert before[state.verbatim[0]] is None
    destinations = state.managed_moves(moves)
    assert sorted(destinations[:-1]) == sorted((state.vendor / path).resolve() for path in state.verbatim)
    assert destinations[-1] == state.rev.resolve()
    for path in state.local:
        assert f"upstream changed '{path}'" in result.stdout
    assert not (state.transaction.exists() or state.lock.exists())


@pytest.mark.parametrize("fault", ["middle", "pin", "term", "pin_term", "concurrent_edit"])
def test_update_failure_restores_original_bytes_and_new_path_absence(tmp_path, fault):
    state = setup(tmp_path, omit_first=True)
    state.target()
    before = state.snapshot()
    edited = state.verbatim[3]
    hit = "VENDOR_REV" if fault.startswith("pin") else state.verbatim[2]
    mode = "TERM" if fault.endswith("term") else "edit" if fault == "concurrent_edit" else "fail"
    injected = move_wrapper(state, hit, mode, SYNC_EDIT_FILE=str(state.vendor / edited))
    result = state.run(**injected)
    assert Path(injected["SYNC_TRIGGERED"]).is_file()
    if fault == "concurrent_edit":
        assert result.returncode != 0 and edited in result.stdout
        assert state.snapshot() == before | {edited: b"fixture local edit\n"}
        assert (state.transaction / "ready").is_file() and not state.lock.exists()
        return
    assert result.returncode == (128 + signal.SIGTERM if mode == "TERM" else 37), result.stdout
    assert state.snapshot() == before
    assert not (state.transaction.exists() or state.lock.exists())


def test_active_update_excludes_second_writer(tmp_path):
    state = setup(tmp_path)
    state.target()
    before = state.snapshot()
    release = tmp_path / "release-writer"
    injected = move_wrapper(state, state.verbatim[0], "block", SYNC_RELEASE=str(release))
    reached_move = Path(injected["SYNC_TRIGGERED"])
    with subprocess.Popen(state.command("new-version"), cwd=state.repo, env=state.env | injected,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as first:
        try:
            deadline = time.monotonic() + 5
            while not reached_move.exists() and first.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert reached_move.exists()
            git_attempted = tmp_path / "competing-git"
            instrument = command_wrapper(state, "git", """
if [ -n "${SYNC_COMPETITOR_GIT:-}" ]; then touch "$SYNC_COMPETITOR_GIT"; fi
""", SYNC_COMPETITOR_GIT=str(git_attempted))
            second = state.run(**instrument)
            assert second.returncode != 0, second.stdout
            assert "vendor-sync.lock" in second.stdout
            assert not git_attempted.exists()
            assert state.snapshot() == before
        finally:
            release.touch()
            try:
                output, _ = first.communicate(timeout=8)
            except subprocess.TimeoutExpired:
                first.kill()
                first.communicate()
                raise
    assert first.returncode == 0, output


@pytest.mark.parametrize("fault", ["failed_restore", "cleanup", "retired_cleanup", pytest.param(
    "killed", marks=pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="SIGKILL unavailable"),
)])
def test_unfinished_update_material_is_kept_until_explicit_recovery(tmp_path, fault):
    state = setup(tmp_path)
    target = state.target()
    before = state.snapshot()
    if fault == "cleanup":
        injected = move_wrapper(state, "transaction")
    elif fault == "retired_cleanup":
        injected = fail_retired_cleanup(state)
    elif fault == "killed":
        injected = move_wrapper(state, state.verbatim[0], "KILL")
    else:
        injected = move_wrapper(state, state.verbatim[2], SYNC_RESTORE_FAIL=state.verbatim[0])
    result = state.run(**injected)
    if fault in ("cleanup", "retired_cleanup"):
        assert "committed" in result.stdout.lower(), result.stdout
        assert state.rev.read_text().splitlines()[-1] == target
        if fault == "retired_cleanup":
            assert_retired_cleanup(state, result.stdout, before["VENDOR_REV"])
            return
    else:
        assert result.returncode == (-signal.SIGKILL if fault == "killed" else 37), result.stdout
        assert state.rev.read_bytes() == before["VENDOR_REV"]
        assert (state.vendor / state.verbatim[0]).read_bytes() == material("new", state.verbatim[0])
        if fault == "failed_restore":
            assert state.verbatim[0] in result.stdout
    stranded, backup = state.snapshot(), backup_contents(state)
    assert backup
    blocked = state.run()
    assert blocked.returncode != 0, blocked.stdout
    pending = state.lock if fault == "killed" else state.transaction
    assert pending.name in blocked.stdout
    assert state.snapshot() == stranded
    assert backup_contents(state) == backup
    if fault == "killed":
        pid = int((state.lock / "pid").read_text())
        # run() has reaped the writer. Remove only its confirmed stale lock.
        assert pid > 0
        shutil.rmtree(state.lock)
    recovered = state.run("--recover")
    assert recovered.returncode == 0, recovered.stdout
    assert state.snapshot() == (stranded if fault == "cleanup" else before)
    assert not (state.transaction.exists() or state.lock.exists())
    assert state.run().returncode == 0
