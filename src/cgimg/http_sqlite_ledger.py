"""SQLite account ledger with explicit read-only and guarded write access."""
from contextlib import closing, contextmanager, ExitStack, nullcontext
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import sqlite3
from threading import Lock
import time
from time import monotonic_ns
from uuid import uuid4
from weakref import WeakValueDictionary

from cgimg import http_inventory_sqlite as inventory
from cgimg.http_account_lock_timing import defer_pool_timings, measure_pool_timing, record_pool_timing
from cgimg.http_accounts import ID_FIELD, _unique_object
from cgimg.http_managed_schema import L, _binding_aliases, nonblank, validate_records
from cgimg.http_release import ReleaseGate, WriteDenied
from cgimg.http_sqlite_schema import SCHEMA, SCHEMA_VERSION
from cgimg.http_settlement import SettlementFailures


_DATABASE = "accounts.sqlite3"
_SQLITE_WAIT_SECONDS = 0.05
_SETTLEMENT_WAIT_SECONDS = 0.5


class LedgerUnavailable(RuntimeError):
    """The ledger could not safely complete the operation."""


class LedgerBusy(LedgerUnavailable):
    """The operation encountered SQLite writer contention."""


class _Occupied(Exception):
    """A reservation or one of its aliases is already held."""


def _sqlite_busy(exc):
    return getattr(exc, "sqlite_errorcode", 0) & 0xff == sqlite3.SQLITE_BUSY


@contextmanager
def _measure_sqlite_phase(operation, phase):
    started = monotonic_ns()
    outcome = "ok"
    try:
        yield
    except BaseException as exc:
        outcome = "busy" if _sqlite_busy(exc) else "error"
        raise
    finally:
        record_pool_timing(operation, phase, (monotonic_ns() - started) / 1_000_000, outcome)


def _reset_writer_locks():
    global _writer_registry_lock, _writer_locks
    _writer_registry_lock = Lock()
    _writer_locks = WeakValueDictionary()


_reset_writer_locks()
os.register_at_fork(after_in_child=_reset_writer_locks)


@contextmanager
def _writer_turn(path, retry_until):
    # Different handles to one ledger share the same in-process writer lock.
    with _writer_registry_lock:
        lock = _writer_locks.get(path)
        if lock is None:
            lock = _writer_locks[path] = Lock()
    with measure_pool_timing("sqlite_ledger", phase="mutex_wait", busy_error=LedgerBusy):
        if not lock.acquire(timeout=max(0, retry_until - time.monotonic())):
            raise LedgerBusy("SQLite local writer contention")
    try:
        yield
    finally:
        lock.release()


def _reserve_aliases(db, account_id, lease_id, attempt_id=None, *, historical_seq=None):
    try:
        db.execute("INSERT INTO reservations (account_id, lease_id, attempt_id, historical_seq) VALUES (?, ?, ?, ?)",
                   (account_id, lease_id, attempt_id, historical_seq))
        db.execute("""
            INSERT INTO held_aliases (alias, account_id)
            SELECT alias, account_id FROM aliases WHERE account_id = ?
        """, (account_id,))
    except sqlite3.IntegrityError as exc:
        if exc.sqlite_errorcode in (sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY, sqlite3.SQLITE_CONSTRAINT_UNIQUE):
            raise _Occupied from None
        raise


def _decode_account(payload, account_id):
    try:
        account = json.loads(payload, object_pairs_hook=_unique_object)
        if not isinstance(account, dict) or account.get(ID_FIELD) != account_id or L in account:
            raise ValueError
        validate_records([account])
        return account
    except (KeyError, TypeError, ValueError, OverflowError):
        raise LedgerUnavailable("SQLite account row is invalid") from None


@dataclass(frozen=True)
class LedgerIdentity:
    ledger_id: str
    batch_id: str
    version: int = SCHEMA_VERSION


class _LedgerConnection(sqlite3.Connection):
    inventory_writes = None

    def flush_inventory(self):
        if self.inventory_writes is not None:
            try:
                self.inventory_writes.flush()
            except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
                raise LedgerUnavailable("SQLite managed inventory unavailable") from None


@contextmanager
def _connect(path, *, writable):
    mode = "rw" if writable else "ro"
    with closing(sqlite3.connect(
        f"{path.as_uri()}?mode={mode}", uri=True, isolation_level=None, timeout=0, factory=_LedgerConnection
    )) as db:
        if not writable:
            # SQLite resolves trigger functions before checking the read-only mode.
            db.create_function("inventory_account_write", 2, lambda *_: None)
            db.create_function("inventory_dependency_write", 2, lambda *_: None)
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        if db.execute("PRAGMA foreign_keys").fetchone() != (1,):
            raise LedgerUnavailable("SQLite foreign keys are unavailable")
        if db.execute("PRAGMA synchronous").fetchone() != (2,):
            raise LedgerUnavailable("SQLite durable writes are unavailable")
        yield db


@dataclass(frozen=True)
class SqliteLedger:
    path: Path
    identity: LedgerIdentity
    settlements: SettlementFailures = field(default_factory=SettlementFailures, init=False, repr=False, compare=False)
    _isolated_writer: bool = field(default=False, init=False, repr=False)
    _write_gate: ReleaseGate | None = field(default=None, init=False, repr=False)

    @classmethod
    def open_readonly(cls, directory, identity):
        ledger = cls(Path(directory).absolute() / _DATABASE, identity)
        with ledger._transaction():
            pass
        return ledger

    @classmethod
    def open_guarded(cls, directory, identity, permit_path):
        """Open an existing ledger whose writes each require the matching permit."""
        ledger = cls.open_readonly(directory, identity)
        gate = ReleaseGate(permit_path, ledger.path, sqlite_identity=identity)
        if ledger.path.parent.resolve() == gate.path.parent:
            raise LedgerUnavailable("SQLite permit and ledger directories must be separate")
        object.__setattr__(ledger, "_write_gate", gate)
        return ledger

    @contextmanager
    def keep_wal_open(self):
        """Keep a read-only connection alive without pinning a read snapshot."""
        with _connect(self.path, writable=False) as db:
            if db.execute("PRAGMA journal_mode").fetchone() != ("wal",):
                raise LedgerUnavailable("SQLite WAL is unavailable")
            yield

    @contextmanager
    def _transaction(self, *, write=False, settlement=False):
        gate = self._write_gate if write else None
        if write and not (self._isolated_writer or gate):
            raise LedgerUnavailable("SQLite ledger is read-only")
        # Give already-submitted work longer to enter the transaction. Never replay its body.
        retry_until = time.monotonic() + (_SETTLEMENT_WAIT_SECONDS if settlement else _SQLITE_WAIT_SECONDS)
        with defer_pool_timings():
            turn = _writer_turn(gate.ledger if gate else self.path.resolve(), retry_until) if write else nullcontext()
            with turn:
                yield from self._retry_transaction(write, gate, retry_until)

    def _retry_transaction(self, write, gate, retry_until):
        started = monotonic_ns()
        operation = "sqlite_write_transaction" if write else "sqlite_read_transaction"
        while True:
            try:
                # Hold the permit lock through commit and disconnect.
                with ExitStack() as stack:
                    with _measure_sqlite_phase(operation, "connect"):
                        if gate is not None:
                            stack.enter_context(gate.write())
                        db = stack.enter_context(_connect(self.path, writable=write))
                    stack.enter_context(db)
                    with _measure_sqlite_phase(operation, "begin"):
                        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    with _measure_sqlite_phase(operation, "verify"):
                        if (db.execute("PRAGMA journal_mode").fetchone() != ("wal",)
                                or db.execute("PRAGMA user_version").fetchone() != (SCHEMA_VERSION,)
                                or self.identity.version != SCHEMA_VERSION
                                or db.execute("SELECT ledger_id, batch_id FROM ledger WHERE singleton = 1").fetchone()
                                != (self.identity.ledger_id, self.identity.batch_id)):
                            raise LedgerUnavailable("SQLite ledger identity or schema mismatch")
                    record_pool_timing("sqlite_ledger", "lock_wait", (monotonic_ns() - started) / 1_000_000)
                    retry_until = None  # Never repeat the caller's work or commit.
                    with _measure_sqlite_phase(operation, "transaction_body"):
                        if write:
                            db.inventory_writes = inventory.Writes(db)
                        yield db
                        db.flush_inventory()
                    # The connection context still rolls back on errors and exits
                    # without another commit once this transaction is closed.
                    with _measure_sqlite_phase(operation, "commit"):
                        db.commit()
                return
            except WriteDenied:
                raise LedgerUnavailable("SQLite ledger writes are frozen") from None
            except (sqlite3.Error, OSError) as exc:
                if not _sqlite_busy(exc):
                    raise LedgerUnavailable("SQLite ledger unavailable") from None
                if retry_until is not None and (remaining := retry_until - time.monotonic()) > 0:
                    time.sleep(min(0.001, remaining))  # The permit lock is already released.
                    if time.monotonic() < retry_until:
                        continue
                if retry_until is not None:
                    record_pool_timing("sqlite_ledger", "lock_wait", (monotonic_ns() - started) / 1_000_000, "busy")
                raise LedgerBusy("SQLite ledger contention") from None

    def get_account(self, account_id):
        with self._transaction() as db:
            row = db.execute("SELECT payload FROM accounts WHERE id = ?", (account_id,)).fetchone()
        return _decode_account(row[0], account_id) if row is not None else None

    def insert_account(self, row):
        """Insert one validated account into the isolated ledger."""
        if not isinstance(row, dict) or not nonblank(row.get(ID_FIELD)) or L in row:
            raise ValueError("Invalid account or unsupported existing lease")
        validate_records([row])
        payload = json.dumps(row, ensure_ascii=True, allow_nan=False)
        account_id = row[ID_FIELD]
        aliases = [(account_id, alias) for alias in _binding_aliases(row)]
        with self._transaction(write=True) as db:
            db.execute("INSERT INTO accounts (payload) VALUES (?)", (payload,))
            db.executemany("INSERT INTO aliases VALUES (?, ?)", aliases)

    def reserve_identity(self, account_id):
        """Reserve aliases in one transaction. No upstream work is authorized here."""
        lease_id = uuid4().hex
        try:
            with self._transaction(write=True) as db:
                _reserve_aliases(db, account_id, lease_id)
        except _Occupied:
            return None
        return lease_id

    def release_reservation(self, account_id, lease_id):
        with self._transaction(write=True) as db:
            deleted = db.execute(
                "DELETE FROM reservations WHERE account_id = ? AND lease_id = ?"
                " AND attempt_id IS NULL AND historical_seq IS NULL AND maintenance_claimed_at IS NULL",
                (account_id, lease_id))
            return deleted.rowcount == 1


def initialize_isolated(directory, batch_id):
    """Create an empty ledger in a new private directory for local validation."""
    if not nonblank(batch_id):
        raise ValueError("SQLite ledger batch ID is required")
    directory = Path(directory).absolute()
    directory.mkdir(mode=0o700)
    path = directory / _DATABASE
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    identity = LedgerIdentity(uuid4().hex, batch_id)
    try:
        with _connect(path, writable=True) as db:
            if db.execute("PRAGMA journal_mode=WAL").fetchone() != ("wal",):
                raise LedgerUnavailable("SQLite WAL is unavailable")
            db.executescript(f"BEGIN IMMEDIATE;\n{SCHEMA}\nPRAGMA user_version={SCHEMA_VERSION};")
            db.execute("INSERT INTO ledger VALUES (1, ?, ?)", (identity.ledger_id, identity.batch_id))
            inventory.initialize(db)
            db.commit()
        for location in (directory, directory.parent):
            fd = os.open(location, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    except sqlite3.Error:
        raise LedgerUnavailable("SQLite ledger initialization failed") from None
    ledger = SqliteLedger.open_readonly(directory, identity)
    object.__setattr__(ledger, "_isolated_writer", True)
    return ledger
