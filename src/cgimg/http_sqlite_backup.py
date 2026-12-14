"""Consistent read-only copies of isolated SQLite ledgers."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3

from cgimg.http_sqlite_ledger import LedgerBusy, LedgerUnavailable, SqliteLedger, _DATABASE


def _stop_on_contention(status, _remaining, _total):
    if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        raise LedgerBusy("SQLite ledger backup encountered contention")


def _sync(path, *, directory=False):
    fd = os.open(path, os.O_RDONLY | (os.O_DIRECTORY if directory else 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def backup_ledger(ledger: SqliteLedger, directory: Path) -> SqliteLedger:
    """Copy a verified snapshot into a new private directory and reopen it read-only."""
    directory = Path(directory).absolute()
    directory.mkdir(mode=0o700)
    partial = directory / "backup.incomplete"
    try:
        with ledger._transaction() as source:
            fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            with closing(sqlite3.connect(partial, timeout=0)) as target:
                source.backup(target, progress=_stop_on_contention, sleep=0)
                if (target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                        or target.execute("PRAGMA foreign_key_check").fetchone() is not None):
                    raise LedgerUnavailable("SQLite ledger backup failed integrity checks")
                # Store all copied data in the main file before publishing its final name.
                if target.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                    raise LedgerBusy("SQLite ledger backup could not be checkpointed")
        with SqliteLedger(partial, ledger.identity)._transaction():
            pass
        _sync(partial)
        partial.rename(directory / _DATABASE)
        _sync(directory, directory=True)
        _sync(directory.parent, directory=True)
        return SqliteLedger.open_readonly(directory, ledger.identity)
    except (sqlite3.Error, OSError):
        raise LedgerUnavailable("SQLite ledger backup unavailable") from None
