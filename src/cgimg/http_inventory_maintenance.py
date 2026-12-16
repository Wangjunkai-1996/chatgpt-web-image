"""Initialize local JSON revisions or prepare a new SQLite ledger from an offline backup."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from uuid import uuid4

from cgimg import http_accounts, http_inventory_sqlite as inventory
from cgimg.http_account_import import _publish
from cgimg.http_sqlite_backup import _stop_on_contention, _sync
from cgimg.http_sqlite_ledger import LedgerIdentity, LedgerUnavailable, SqliteLedger, _connect, _DATABASE
from cgimg.http_sqlite_schema import SCHEMA_VERSION


def prepare_sqlite_copy(source_directory, target_directory, *, expected_identity):
    """Copy v11 or v12 offline evidence to a private directory with a fresh identity and epoch."""
    source = Path(source_directory).resolve() / _DATABASE
    target = Path(target_directory).absolute()
    if os.path.lexists(target):
        raise FileExistsError(target)
    if expected_identity.version not in (11, SCHEMA_VERSION):
        raise LedgerUnavailable("Unsupported inventory upgrade schema")
    target.parent.mkdir(parents=True, exist_ok=True)
    identity = LedgerIdentity(uuid4().hex, expected_identity.batch_id)
    with TemporaryDirectory(prefix=".cgimg-inventory-", dir=target.parent) as staging:
        partial = Path(staging) / _DATABASE
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        try:
            with _connect(source, writable=False) as old, closing(sqlite3.connect(partial, timeout=0)) as copy:
                old.execute("BEGIN")
                if (old.execute("PRAGMA user_version").fetchone() != (expected_identity.version,)
                        or old.execute("SELECT ledger_id, batch_id FROM ledger WHERE singleton=1").fetchone()
                        != (expected_identity.ledger_id, expected_identity.batch_id)):
                    raise LedgerUnavailable("Inventory backup identity mismatch")
                old.backup(copy, progress=_stop_on_contention, sleep=0)
            with _connect(partial, writable=True) as db, db:
                if (db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                        or db.execute("PRAGMA foreign_key_check").fetchone() is not None):
                    raise LedgerUnavailable("Inventory backup failed integrity checks")
                if db.execute("PRAGMA journal_mode=WAL").fetchone() != ("wal",):
                    raise LedgerUnavailable("Inventory backup requires WAL")
                if expected_identity.version == 11:
                    db.executescript(f"BEGIN IMMEDIATE;\n{inventory.SCHEMA}\nPRAGMA user_version={SCHEMA_VERSION};")
                else:
                    db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE ledger SET ledger_id = ? WHERE singleton = 1", (identity.ledger_id,))
                inventory.initialize(db)
                db.commit()
                if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                    raise LedgerUnavailable("Inventory backup could not be checkpointed")
        except (sqlite3.Error, ValueError):
            raise LedgerUnavailable("Inventory backup could not be prepared") from None
        candidate = SqliteLedger.open_readonly(Path(staging), identity)
        _sync(partial)
        _publish(candidate, target)
    return identity


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="storage", required=True)
    json_store = actions.add_parser("json", help="Initialize or rotate revisions in CGIMG_HTTP_ACCOUNT_DIR")
    json_store.add_argument("--service-stopped", action="store_true", required=True)
    sqlite_store = actions.add_parser("sqlite", help="Prepare a new ledger from verified offline backup")
    sqlite_store.add_argument("source", type=Path)
    sqlite_store.add_argument("target", type=Path)
    sqlite_store.add_argument("--ledger-id", required=True)
    sqlite_store.add_argument("--batch", required=True)
    sqlite_store.add_argument("--schema-version", type=int, choices=(11, SCHEMA_VERSION), required=True)
    args = parser.parse_args(argv)
    try:
        if args.storage == "json":
            if not Path(os.environ.get("CGIMG_HTTP_ACCOUNT_DIR", "")).is_absolute():
                parser.error("CGIMG_HTTP_ACCOUNT_DIR must be explicit and absolute")
            http_accounts.rotate_inventory_epoch()
            return 0
        identity = prepare_sqlite_copy(args.source, args.target, expected_identity=LedgerIdentity(
            args.ledger_id, args.batch, args.schema_version,
        ))
    except (OSError, http_accounts.StoreUnavailable, LedgerUnavailable):
        parser.exit(1, "Inventory initialization failed\n")
    print(json.dumps({"ledger_id": identity.ledger_id, "batch_id": identity.batch_id,
                      "schema_version": identity.version}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
