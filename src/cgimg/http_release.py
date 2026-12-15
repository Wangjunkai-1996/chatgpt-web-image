"""Durable account-store admission control for the single HTTP instance."""
from contextlib import ExitStack, contextmanager
from contextvars import Context, ContextVar
import fcntl
import json
import os
from pathlib import Path
import tempfile
from threading import Lock
from uuid import uuid4


STATE_ENV = "CGIMG_HTTP_RELEASE_STATE"
ADMITTED_ENV = "CGIMG_HTTP_DRAIN_ADMITTED"
INSTANCE_FD_ENV = "CGIMG_HTTP_INSTANCE_FD"
_admitted = ContextVar("http_release_admitted", default=None)
_maintenance_claim = ContextVar("http_maintenance_claim", default=False)
_instance_fd = None
_MODES = {"running", "draining", "frozen"}


class WriteDenied(RuntimeError):
    """The release state does not permit an HTTP account-store write."""


def _state_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate release state fields")
    return value


class ReleaseGate:
    def __init__(self, path, ledger, *, sqlite_identity=None):
        self.path = Path(path).resolve()
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self.instance_path = self.path.with_name(self.path.name + ".instance")
        self.pending_path = self.path.with_name(self.path.name + ".pending")
        self.ledger = Path(ledger).resolve()
        self._target = None
        if sqlite_identity is not None:
            self._target = {
                "backend": "sqlite", "path": str(self.ledger),
                "ledger_id": sqlite_identity.ledger_id, "batch_id": sqlite_identity.batch_id,
                "schema_version": sqlite_identity.version,
            }
        self._scope = (str(self.path), str(self.ledger), self._target)
        self._counts_lock = Lock()
        self._counts = {"requests": 0, "maintenance": 0}
        self.shutdown_incomplete = False

    @contextmanager
    def _locked(self, mode):
        with self.lock_path.open("rb") as file:
            fcntl.flock(file, mode)
            yield

    def _read(self):
        try:
            if self.pending_path.exists():
                return {}
            record = json.loads(self.path.read_text(encoding="utf-8"), object_pairs_hook=_state_object)
            if (not isinstance(record, dict) or record.get("mode") not in _MODES
                    or not isinstance(record.get("revision"), str) or not record["revision"]):
                return {}
            if self._target is None:
                if ("version" in record or "target" in record or record.get("backend") != "json"
                        or record.get("ledger") != str(self.ledger)):
                    return {}
            elif (set(record) != {"version", "target", "mode", "revision"}
                    or type(record["version"]) is not int or record["version"] != 2
                    or record["target"] != self._target
                    or type(record["target"]["schema_version"]) is not int):
                return {}
            return record
        except (OSError, ValueError, TypeError, RecursionError):
            return {}

    def snapshot(self):
        try:
            with self._locked(fcntl.LOCK_SH), self._counts_lock:
                state = self._read()
                return {"mode": state.get("mode", "frozen"), "revision": state.get("revision"), **self._counts}
        except OSError:
            with self._counts_lock:
                return {"mode": "frozen", "revision": None, **self._counts}

    @contextmanager
    def enter(self, kind="requests", *, wait=True):
        accepted = False
        try:
            mode = fcntl.LOCK_SH if wait else fcntl.LOCK_SH | fcntl.LOCK_NB
            with self._locked(mode), self._counts_lock:
                if self._read().get("mode") == "running" and self.ledger.is_file():
                    self._counts[kind] += 1
                    accepted = True
        except OSError:
            pass
        if not accepted:
            yield False
            return
        admitted = _admitted.set(self._scope)
        try:
            yield True
        finally:
            _admitted.reset(admitted)
            with self._counts_lock:
                self._counts[kind] -= 1

    @contextmanager
    def write(self):
        # Hold the shared release lock through file replacement and directory fsync.
        # A mode transition takes the exclusive lock on the same persistent inode.
        with ExitStack() as locks:
            try:
                locks.enter_context(self._locked(fcntl.LOCK_SH))
            except OSError:
                raise WriteDenied("HTTP release state unavailable") from None
            mode = self._read().get("mode")
            may_drain = not _maintenance_claim.get() and (_admitted.get() == self._scope or self.worker_admitted())
            if not self.ledger.is_file() or (mode != "running" and not (mode == "draining" and may_drain)):
                raise WriteDenied("HTTP account store is frozen")
            yield

    def worker_admitted(self):
        try:
            scope = json.loads(os.environ.get(ADMITTED_ENV, "null"))
        except (ValueError, RecursionError):
            return False
        if scope != list(self._scope):
            return False
        try:
            return os.path.samestat(os.fstat(int(os.environ[INSTANCE_FD_ENV])), self.instance_path.stat())
        except (KeyError, OSError, ValueError, OverflowError):
            return False

    @contextmanager
    def instance(self, *, require_existing=False):
        """A worker inherits this descriptor so a replacement cannot race an orphan."""
        global _instance_fd
        if _instance_fd is not None:
            raise RuntimeError("Another HTTP release controller is active")
        parent = self.path.parent.stat()
        if parent.st_uid != os.getuid() or parent.st_mode & 0o077:
            raise RuntimeError("HTTP release directory must be private to the service user")
        flags = os.O_RDONLY | os.O_NOFOLLOW
        if not require_existing:
            flags |= os.O_CREAT
        fd = os.open(self.instance_path, flags, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _instance_fd = fd
            try:
                yield
            finally:
                if not self.shutdown_incomplete:
                    _instance_fd = None
        finally:
            if not self.shutdown_incomplete:
                os.close(fd)

    def transition(self, mode, *, revision=None, initialize=False):
        """Use the operator command to verify drain status before calling freeze."""
        if self._target is not None:
            raise ValueError("SQLite permit publication requires an offline cutover")
        if mode not in _MODES:
            raise ValueError("Unknown HTTP release mode")
        if initialize:
            fd = os.open(self.lock_path, os.O_RDONLY | os.O_CREAT, 0o600)
            os.close(fd)
        with self._locked(fcntl.LOCK_EX):
            old = self._read()
            if initialize:
                if mode != "running" or self.path.exists():
                    raise ValueError("HTTP release state already exists")
            elif not old or (revision is not None and old["revision"] != revision):
                raise ValueError("HTTP release state has changed or is unavailable")
            elif mode == "frozen" and (old["mode"] != "draining" or revision is None):
                raise ValueError("A verified drain is required before freezing")
            elif mode == "draining" and old["mode"] not in ("running", "draining"):
                raise ValueError("HTTP release state is frozen")
            new = {"mode": mode, "revision": uuid4().hex, "backend": "json", "ledger": str(self.ledger)}
            self._publish_locked(new)
            return new["revision"]

    def _publish_locked(self, record):
        """Publish state while holding the exclusive release lock."""
        running = record["mode"] == "running"
        fd, temporary = tempfile.mkstemp(dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(record, file)
                file.flush()
                os.fsync(file.fileno())
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                if running:
                    marker = os.open(self.pending_path, os.O_CREAT | os.O_EXCL | os.O_RDONLY, 0o600)
                    os.close(marker)
                    os.fsync(directory)
                os.replace(temporary, self.path)
                os.fsync(directory)
                if running:
                    # Only remove the marker after the new state is durable.
                    self.pending_path.unlink()
            finally:
                os.close(directory)
        finally:
            Path(temporary).unlink(missing_ok=True)


def configured_gate(ledger):
    path = os.environ.get(STATE_ENV)
    return ReleaseGate(path, ledger) if path else None


@contextmanager
def maintenance_claim():
    token = _maintenance_claim.set(True)
    try:
        yield
    finally:
        _maintenance_claim.reset(token)


def admitted_context():
    context = Context()
    context.run(_admitted.set, _admitted.get())
    return context


def worker_options(options, **values):
    env = {**options.get("env", os.environ), **values}
    env.pop(ADMITTED_ENV, None)
    env.pop(INSTANCE_FD_ENV, None)
    options = {**options, "env": env}
    if _instance_fd is not None:
        env[INSTANCE_FD_ENV] = str(_instance_fd)
        if (scope := _admitted.get()) is not None:
            env[ADMITTED_ENV] = json.dumps(scope, separators=(",", ":"))
        options["pass_fds"] = (*options.get("pass_fds", ()), _instance_fd)
    return options
