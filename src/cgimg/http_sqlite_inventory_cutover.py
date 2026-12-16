"""Authorize a verified v12 inventory ledger while retaining the frozen v11 permit."""
import argparse
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from cgimg.http_release import ReleaseGate
from cgimg.http_sqlite_ledger import LedgerIdentity, _DATABASE, _connect
from cgimg.http_sqlite_schema import SCHEMA_VERSION

_V11_TABLES = {
    "accounts", "aliases", "generation_attempts", "held_aliases", "ledger",
    "managed_generation_evidence", "reservations",
}


class InventoryCutoverError(RuntimeError):
    """A fixed operator error code for a refused inventory cutover."""


def state_sha256(directory, identity):
    """Hash one checked SQLite snapshot for either side of the v11 to v12 copy."""
    path = Path(directory).resolve() / _DATABASE
    digest = sha256(b"cgimg-frozen-sqlite-v1\n")

    def feed(row):
        digest.update(json.dumps(row, ensure_ascii=True, allow_nan=False).encode("ascii") + b"\n")

    def identifier(value):
        return '"' + value.replace('"', '""') + '"'

    try:
        with _connect(path, writable=False) as db:
            db.execute("BEGIN")
            if (db.execute("PRAGMA journal_mode").fetchone() != ("wal",)
                    or db.execute("PRAGMA user_version").fetchone() != (identity.version,)
                    or db.execute("SELECT ledger_id, batch_id FROM ledger WHERE singleton=1").fetchone()
                    != (identity.ledger_id, identity.batch_id)
                    or db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                    or db.execute("PRAGMA foreign_key_check").fetchone() is not None):
                raise InventoryCutoverError("sqlite_snapshot_identity_or_integrity_mismatch")
            for kind, name, owner, definition in db.execute(
                    "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY type, name"):
                feed(("schema", kind, name, owner, definition))
                if kind == "table":
                    table = identifier(name)
                    columns = db.execute(f"SELECT * FROM {table} LIMIT 0").description
                    order = ", ".join(f"{identifier(column[0])} COLLATE BINARY" for column in columns)
                    for row in db.execute(f"SELECT * FROM {table} ORDER BY {order}"):
                        feed(("row", row))
    except InventoryCutoverError:
        raise
    except (OSError, sqlite3.Error, TypeError, ValueError, OverflowError, RecursionError):
        raise InventoryCutoverError("sqlite_snapshot_unavailable") from None
    return digest.hexdigest()


def _rows(db, table):
    quoted = '"' + table.replace('"', '""') + '"'
    columns = [column[0] for column in db.execute(f"SELECT * FROM {quoted} LIMIT 0").description]
    order = ", ".join('"' + column.replace('"', '""') + '" COLLATE BINARY' for column in columns)
    rows = db.execute(f"SELECT * FROM {quoted} ORDER BY {order}").fetchall()
    if table == "ledger":
        index = columns.index("ledger_id")
        return [tuple("<new-ledger>" if index == i else value for i, value in enumerate(row)) for row in rows]
    return rows


def _verify_preserved_rows(source_directory, old_identity, candidate_directory, new_identity):
    source_path = Path(source_directory).resolve() / _DATABASE
    candidate_path = Path(candidate_directory).resolve() / _DATABASE
    try:
        with _connect(source_path, writable=False) as source, _connect(candidate_path, writable=False) as candidate:
            source_tables = {row[0] for row in source.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            candidate_tables = {row[0] for row in candidate.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            if (not _V11_TABLES.issubset(source_tables) or not source_tables.issubset(candidate_tables)
                    or not {"inventory_epoch", "inventory_sources", "inventory_rows"}.issubset(candidate_tables)):
                raise InventoryCutoverError("sqlite_inventory_tables_mismatch")
            for table in sorted(source_tables):
                source_columns = [row[1] for row in source.execute(
                    f'PRAGMA table_info("{table.replace(chr(34), chr(34) * 2)}")')]
                candidate_columns = [row[1] for row in candidate.execute(
                    f'PRAGMA table_info("{table.replace(chr(34), chr(34) * 2)}")')]
                if source_columns != candidate_columns or _rows(source, table) != _rows(candidate, table):
                    raise InventoryCutoverError("sqlite_inventory_data_mismatch")
            if source.execute("PRAGMA user_version").fetchone() != (old_identity.version,):
                raise InventoryCutoverError("sqlite_source_schema_mismatch")
            if candidate.execute("PRAGMA user_version").fetchone() != (new_identity.version,):
                raise InventoryCutoverError("sqlite_candidate_schema_mismatch")
            if (source.execute("SELECT ledger_id, batch_id FROM ledger WHERE singleton=1").fetchone()
                    != (old_identity.ledger_id, old_identity.batch_id)
                    or candidate.execute("SELECT ledger_id, batch_id FROM ledger WHERE singleton=1").fetchone()
                    != (new_identity.ledger_id, new_identity.batch_id)):
                raise InventoryCutoverError("sqlite_inventory_identity_mismatch")
            managed, = candidate.execute(
                "SELECT COUNT(*) FROM accounts WHERE source_instance IS NOT NULL").fetchone()
            indexed, = candidate.execute("SELECT COUNT(*) FROM inventory_rows").fetchone()
            sources, = candidate.execute(
                "SELECT COUNT(DISTINCT source_instance) FROM accounts WHERE source_instance IS NOT NULL").fetchone()
            indexed_sources, = candidate.execute("SELECT COUNT(*) FROM inventory_sources").fetchone()
            epoch = candidate.execute("SELECT value FROM inventory_epoch WHERE singleton=1").fetchone()
            missing_rows, = candidate.execute("""
                SELECT COUNT(*) FROM accounts AS a
                WHERE a.source_instance IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM inventory_rows AS r
                    WHERE r.source = a.source_instance AND r.account_id = a.source_account_id
                )
            """).fetchone()
            if (managed != indexed or sources != indexed_sources or missing_rows or epoch is None
                    or not re.fullmatch(r"[0-9a-f]{32}", epoch[0])):
                raise InventoryCutoverError("sqlite_inventory_baseline_incomplete")
    except InventoryCutoverError:
        raise
    except (OSError, sqlite3.Error, TypeError, ValueError, IndexError):
        raise InventoryCutoverError("sqlite_inventory_data_unavailable") from None


def _lock_new_target(gate):
    parent = gate.path.parent.stat()
    if parent.st_uid != os.getuid() or parent.st_mode & 0o077:
        raise InventoryCutoverError("new_permit_directory_not_private")
    if gate.path.exists() or gate.pending_path.exists():
        raise InventoryCutoverError("new_permit_already_exists")
    lock_fd = os.open(gate.lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    instance_fd = None
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        instance_fd = os.open(gate.instance_path, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        fcntl.flock(instance_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if gate.path.exists() or gate.pending_path.exists():
            raise InventoryCutoverError("new_permit_already_exists")
        return lock_fd, instance_fd
    except (BlockingIOError, OSError) as exc:
        if instance_fd is not None:
            os.close(instance_fd)
        os.close(lock_fd)
        raise InventoryCutoverError("new_permit_target_busy") from exc
    except BaseException:
        if instance_fd is not None:
            os.close(instance_fd)
        os.close(lock_fd)
        raise


def authorize_inventory_cutover(source_directory, backup_directory, candidate_directory,
                                old_identity, new_identity, old_permit_path, new_permit_path, *,
                                expected_frozen_revision, expected_source_state_sha256,
                                expected_candidate_state_sha256):
    if (old_identity.version != 11 or new_identity.version != SCHEMA_VERSION
            or old_identity.batch_id != new_identity.batch_id
            or old_identity.ledger_id == new_identity.ledger_id):
        raise InventoryCutoverError("unsupported_inventory_identity_transition")
    for value in (expected_source_state_sha256, expected_candidate_state_sha256):
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
            raise InventoryCutoverError("invalid_expected_state_digest")
    if not isinstance(expected_frozen_revision, str) or not expected_frozen_revision.strip():
        raise InventoryCutoverError("invalid_expected_frozen_revision")

    source_directory = Path(source_directory).resolve()
    backup_directory = Path(backup_directory).resolve()
    candidate_directory = Path(candidate_directory).resolve()
    directories = (source_directory, backup_directory, candidate_directory)
    if any(a == b or a in b.parents or b in a.parents
           for index, a in enumerate(directories) for b in directories[index + 1:]):
        raise InventoryCutoverError("sqlite_cutover_directories_must_be_separate")
    old_gate = ReleaseGate(old_permit_path, source_directory / _DATABASE, sqlite_identity=old_identity)
    new_gate = ReleaseGate(new_permit_path, candidate_directory / _DATABASE, sqlite_identity=new_identity)
    if old_gate.path == new_gate.path:
        raise InventoryCutoverError("sqlite_cutover_paths_must_be_separate")
    if any(path == gate.path.parent or path in gate.path.parent.parents or gate.path.parent in path.parents
           for gate in (old_gate, new_gate) for path in directories):
        raise InventoryCutoverError("sqlite_cutover_paths_must_be_separate")

    target_lock_fd = instance_fd = None
    try:
        with old_gate.instance(require_existing=True), old_gate._locked(fcntl.LOCK_EX):
            state = old_gate._read()
            if state.get("mode") != "frozen" or state.get("revision") != expected_frozen_revision:
                raise InventoryCutoverError("old_sqlite_permit_not_frozen")
            source_digest = state_sha256(source_directory, old_identity)
            backup_digest = state_sha256(backup_directory, old_identity)
            candidate_digest = state_sha256(candidate_directory, new_identity)
            if (source_digest != backup_digest or source_digest != expected_source_state_sha256):
                raise InventoryCutoverError("frozen_source_backup_mismatch")
            if candidate_digest != expected_candidate_state_sha256:
                raise InventoryCutoverError("candidate_state_mismatch")
            _verify_preserved_rows(backup_directory, old_identity, candidate_directory, new_identity)
            target_lock_fd, instance_fd = _lock_new_target(new_gate)
            revision = uuid4().hex
            record = {"version": 2, "target": new_gate._target, "mode": "frozen", "revision": revision}
            new_gate._publish_locked(record)
    except BlockingIOError:
        raise InventoryCutoverError("old_sqlite_instance_busy") from None
    finally:
        for fd in (instance_fd, target_lock_fd):
            if fd is not None:
                os.close(fd)
    return {"mode": "frozen", "revision": revision, "old_ledger_id": old_identity.ledger_id,
            "new_ledger_id": new_identity.ledger_id, "batch_id": new_identity.batch_id,
            "old_schema_version": old_identity.version, "schema_version": new_identity.version,
            "source_state_sha256": source_digest, "candidate_state_sha256": candidate_digest}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    digest = actions.add_parser("digest", help="Verify and digest a frozen ledger snapshot")
    digest.add_argument("directory", type=Path)
    digest.add_argument("--ledger-id", required=True)
    digest.add_argument("--batch", required=True)
    digest.add_argument("--schema-version", required=True, type=int, choices=(11, SCHEMA_VERSION))
    authorize = actions.add_parser("authorize", help="Publish a frozen v12 permit after verifying a frozen v11 copy")
    authorize.add_argument("source_directory", type=Path)
    authorize.add_argument("backup_directory", type=Path)
    authorize.add_argument("candidate_directory", type=Path)
    authorize.add_argument("--old-permit-path", required=True, type=Path)
    authorize.add_argument("--new-permit-path", required=True, type=Path)
    authorize.add_argument("--old-ledger-id", required=True)
    authorize.add_argument("--new-ledger-id", required=True)
    authorize.add_argument("--batch", required=True)
    authorize.add_argument("--expected-frozen-revision", required=True)
    authorize.add_argument("--expected-source-state-sha256", required=True)
    authorize.add_argument("--expected-candidate-state-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == "digest":
            report = {"state_sha256": state_sha256(
                args.directory, LedgerIdentity(args.ledger_id, args.batch, args.schema_version))}
        else:
            report = authorize_inventory_cutover(
                args.source_directory, args.backup_directory, args.candidate_directory,
                LedgerIdentity(args.old_ledger_id, args.batch, 11),
                LedgerIdentity(args.new_ledger_id, args.batch, SCHEMA_VERSION),
                args.old_permit_path, args.new_permit_path,
                expected_frozen_revision=args.expected_frozen_revision,
                expected_source_state_sha256=args.expected_source_state_sha256,
                expected_candidate_state_sha256=args.expected_candidate_state_sha256,
            )
    except InventoryCutoverError as exc:
        report = {"blockers": [str(exc)]}
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
        report = {"blockers": ["sqlite_inventory_cutover_unavailable"]}
    print(json.dumps(report, sort_keys=True))
    return int("blockers" in report)


if __name__ == "__main__":
    raise SystemExit(main())
