"""Report the candidate Python's SQLite build and test a private WAL ledger."""
import _sqlite3
import argparse
from contextlib import closing
from hashlib import file_digest
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory

from cgimg.http_accounts import ID_FIELD
from cgimg.http_sqlite_backup import backup_ledger
from cgimg.http_sqlite_ledger import LedgerUnavailable, SqliteLedger, initialize_isolated


def _upstream_wal_reset_fix(version):
    # Official maintenance releases listed in SQLite's WAL documentation.
    return version >= (3, 51, 3) or version in {(3, 44, 6), (3, 50, 7)}


def _debian_package(library):
    try:
        result = subprocess.run(["dpkg-query", "--search", str(library)], capture_output=True,
                                text=True, timeout=3, check=True)
        owner, separator, _ = result.stdout.strip().partition(": ")
        if not separator or "\n" in owner:
            return None
        result = subprocess.run(["dpkg-query", "--show", "--showformat=${Version}", owner],
                                capture_output=True, text=True, timeout=3, check=True)
        return {"name": owner, "version": result.stdout.strip()}
    except (OSError, subprocess.SubprocessError):
        return None


def _linked_library():
    try:
        lines = Path("/proc/self/maps").read_text().splitlines()
    except OSError:
        return None
    paths = set()
    for line in lines:
        fields = line.split(maxsplit=5)
        if len(fields) == 6 and fields[5].startswith("/"):
            path = Path(fields[5])
            if path.name.startswith("libsqlite3.so"):
                paths.add(path)
    if len(paths) != 1:
        return None
    library, = paths
    try:
        with library.open("rb") as binary:
            digest = file_digest(binary, "sha256").hexdigest()
    except OSError:
        return None
    return {"path": str(library), "sha256": digest, "debian_package": _debian_package(library)}


def _exercise_ledger(directory):
    with TemporaryDirectory(prefix=".cgimg-sqlite-check-", dir=directory) as sandbox:
        root = Path(sandbox)
        source = initialize_isolated(root / "source", "runtime-rehearsal")
        row = {ID_FIELD: "synthetic", "user_id": "synthetic"}
        with source._transaction(write=True) as db:
            # The shared connector enforces WAL, foreign keys and synchronous=FULL.
            try:
                db.execute("INSERT INTO aliases VALUES ('missing', 'synthetic')")
            except sqlite3.IntegrityError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY:
                    raise
            else:
                raise LedgerUnavailable("Foreign keys were not enforced")
        with source._transaction() as earlier:
            source.insert_account(row)
            lease = source.reserve_identity(row[ID_FIELD])
            wal = source.path.with_name(source.path.name + "-wal")
            if not lease or wal.stat().st_size <= 32 or earlier.execute("SELECT 1 FROM accounts").fetchone():
                raise LedgerUnavailable("A prior reader did not retain its WAL snapshot")
            readonly = SqliteLedger.open_readonly(source.path.parent, source.identity)
            if readonly.get_account(row[ID_FIELD]) != row:
                raise LedgerUnavailable("Read-only ledger missed a committed WAL row")
            with readonly._transaction() as db:
                try:
                    db.execute("UPDATE ledger SET batch_id = batch_id")
                except sqlite3.OperationalError as exc:
                    if exc.sqlite_errorcode & 0xff != sqlite3.SQLITE_READONLY:
                        raise
                else:
                    raise LedgerUnavailable("Read-only connection allowed SQLite writes")
            backup = backup_ledger(source, root / "backup")
        if backup.get_account(row[ID_FIELD]) != row:
            raise LedgerUnavailable("Backup missed a committed WAL row")
        with backup._transaction() as db:
            if db.execute("SELECT lease_id FROM reservations").fetchall() != [(lease,)]:
                raise LedgerUnavailable("Backup missed a committed identity reservation")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Existing writable directory on a private temporary local volume")
    args = parser.parse_args(argv)
    with closing(sqlite3.connect(":memory:")) as db:
        version, source_id = db.execute("SELECT sqlite_version(), sqlite_source_id()").fetchone()
        options = [row[0] for row in db.execute("PRAGMA compile_options")]
    library = _linked_library()
    blockers = []
    if library is None:
        blockers.append("linked_sqlite_library_unverified")
    if not _upstream_wal_reset_fix(sqlite3.sqlite_version_info):
        blockers.append("wal_reset_fix_unverified")
    try:
        _exercise_ledger(args.directory)
    except (LedgerUnavailable, OSError, sqlite3.Error):
        blockers.append("private_ledger_check_failed")
    print(json.dumps({"source_revision": os.getenv("CGIMG_SOURCE_REVISION"), "sqlite_version": version,
                      "sqlite_source_id": source_id, "sqlite_extension": getattr(_sqlite3, "__file__", None),
                      "compile_options": options, "linked_library": library, "blockers": blockers,
                      "ready": not blockers}, sort_keys=True))
    return int(bool(blockers))


if __name__ == "__main__":
    raise SystemExit(main())
