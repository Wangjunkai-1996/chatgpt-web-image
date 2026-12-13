"""Local Git repositories for the vendor sync script tests."""
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
VENDOR = Path("src/cgimg/_vendor")
SCRIPT = Path("scripts/update-vendor.sh")
TRANSACTION_SCRIPT = SCRIPT.with_name("vendor-sync-transaction.sh")


def paths(script, name):
    return tuple(re.search(rf"^{name}=\(\n(.*?)^\)", script, re.M | re.S)[1].split())


def put(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def contents(path):
    if path.is_file():
        return path.read_bytes()


def material(version, path):
    # Preserve a literal interior CR to expose excessive newline normalization.
    return f"# {version}\n# {path}\r interior\n".encode()


@dataclass
class Sync:
    repo: Path
    upstream: Path
    env: dict
    verbatim: tuple
    local: tuple
    old: str = ""

    @property
    def vendor(self):
        return self.repo / VENDOR

    @property
    def rev(self):
        return self.repo / "VENDOR_REV"

    @property
    def lock(self):
        return self.repo / "scratch/vendor-sync.lock"

    @property
    def transaction(self):
        return self.repo / "scratch/vendor-sync-transaction"

    def git(self, *args):
        return subprocess.run(["git", "-C", self.upstream, *args], env=self.env, check=True,
                              capture_output=True, text=True, timeout=8).stdout.strip()

    def target(self, *, missing=(), symlink=None):
        for path in (*self.verbatim, *self.local):
            file = self.upstream / path
            if path in missing:
                file.unlink(missing_ok=True)
            elif path == symlink:
                file.unlink(missing_ok=True)
                try:
                    file.symlink_to("fake-link")
                except (NotImplementedError, PermissionError) as exc:
                    pytest.skip(f"Cannot create fixture symlink: {exc}")
            else:
                put(file, material("new", path))
        self.git("add", "-A")
        self.git("commit", "-qm", "target")
        self.git("tag", "-a", "new-version", "-m", "annotated fixture tag")
        return self.git("rev-parse", "HEAD")

    def snapshot(self):
        return {path: contents(self.vendor / path) for path in (*self.verbatim, *self.local, "__init__.py")} | {
            "VENDOR_REV": contents(self.rev),
            "unrelated": contents(self.repo / "local-work.txt"),
        }

    def managed_moves(self, log):
        lines = log.read_text().splitlines() if log.exists() else ()
        paths = [Path(line).resolve() for line in lines]
        return [path for path in paths if self.vendor.resolve() in path.parents or path == self.rev.resolve()]

    def command(self, ref):
        return ["bash", str(self.repo / SCRIPT), ref]

    def run(self, ref="new-version", **extra_env):
        return subprocess.run(self.command(ref), cwd=self.repo, env=self.env | extra_env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=8)


def setup(tmp_path, *, omit_first=False):
    upstream, repo = tmp_path / "upstream", tmp_path / "client repo"
    upstream.mkdir()
    script = (ROOT / SCRIPT).read_text()
    verbatim, local = paths(script, "VERBATIM"), paths(script, "LOCAL")
    assert len(set(verbatim + local)) == len(verbatim) + len(local)
    assert set((*verbatim, *local, "__init__.py")) == {
        file.relative_to(ROOT / VENDOR).as_posix() for file in (ROOT / VENDOR).rglob("*.py")
    }
    script, count = re.subn(r'^UPSTREAM_URL="[^"\n]*"$',
                            lambda _: f"UPSTREAM_URL={shlex.quote(str(upstream))}", script, flags=re.M)
    assert count == 1
    put(repo / SCRIPT, script.encode())
    shutil.copyfile(ROOT / TRANSACTION_SCRIPT, repo / TRANSACTION_SCRIPT)
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="file",
               GIT_AUTHOR_NAME="Offline Fixture", GIT_AUTHOR_EMAIL="fixture@example.test",
               GIT_COMMITTER_NAME="Offline Fixture", GIT_COMMITTER_EMAIL="fixture@example.test")
    state = Sync(repo, upstream, env, verbatim, local)
    new_path = verbatim[0] if omit_first else None
    state.git("init", "-q")
    for path in (*verbatim, *local):
        if path != new_path:
            put(upstream / path, material("old", path))
    state.git("add", "-A")
    state.git("commit", "-qm", "original")
    state.old = state.git("rev-parse", "HEAD")
    for path in verbatim:
        if path != new_path:
            put(repo / VENDOR / path, material("old", path))
    for path in (*local, "__init__.py"):
        put(repo / VENDOR / path, material("local", path))
    put(state.rev, f"# fixture pin\n\n{state.old}\n".encode())
    put(repo / "local-work.txt", b"unrelated local work\n")
    return state


def command_wrapper(state, name, body, **env):
    command = shutil.which(name)
    assert command, name
    binary = state.repo.parent / "fixture-bin" / name
    put(binary, f'#!/bin/bash\nreal={shlex.quote(command)}\n{body}\nexec "$real" "$@"\n'.encode())
    binary.chmod(0o755)
    return {"PATH": str(binary.parent) + os.pathsep + state.env["PATH"], **env}


MOVE_WRAPPER = """
destination="${@: -1}"
if [ -n "${SYNC_LOG:-}" ]; then
    printf '%s\n' "$destination" >> "$SYNC_LOG"
fi
case "$destination" in
    */"$SYNC_HIT")
        if [ ! -e "$SYNC_TRIGGERED" ]; then
            touch "$SYNC_TRIGGERED"
            case "$SYNC_MODE" in
                fail) exit 37 ;;
                block)
                    while [ ! -e "$SYNC_RELEASE" ]; do sleep 0.02; done ;;
                edit)
                    "$real" "$@" || exit "$?"
                    printf '%s\n' 'fixture local edit' > "$SYNC_EDIT_FILE"
                    exit 0 ;;
                TERM|KILL)
                    "$real" "$@" || exit "$?"
                    kill -s "$SYNC_MODE" "$PPID"
                    exit 0 ;;
            esac
        fi ;;
    */"${SYNC_RESTORE_FAIL:-never-restore}")
        [ ! -e "$SYNC_TRIGGERED" ] || exit 38 ;;
esac
"""


def move_wrapper(state, hit="no-matching-destination", mode="fail", **env):
    return command_wrapper(state, "mv", MOVE_WRAPPER, SYNC_HIT=hit, SYNC_MODE=mode,
                           SYNC_TRIGGERED=str(state.repo.parent / "move-triggered"), **env)


def fail_retired_cleanup(state):
    return command_wrapper(state, "rm", """
case "${@: -1}" in */vendor-sync-cleanup.*) exit 39 ;; esac
""")


def backup_contents(state):
    return {path.relative_to(state.transaction): path.read_bytes()
            for path in state.transaction.rglob("*") if path.is_file()}


def assert_retired_cleanup(state, report, previous_pin):
    retired, = state.transaction.parent.glob("vendor-sync-cleanup.*")
    assert retired.name in report
    assert (retired / "transaction/previous/VENDOR_REV").read_bytes() == previous_pin
    committed = state.snapshot()
    assert state.run().returncode == 0 and state.snapshot() == committed
