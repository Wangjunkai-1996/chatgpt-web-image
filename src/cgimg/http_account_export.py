"""Export the representable account state of a frozen SQLite rehearsal ledger."""
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time

from cgimg.auth.store import CURRENT_VERSION
from cgimg.http_account_migration import _inspect_snapshot
from cgimg.http_accounts import ID_FIELD, MANAGED_FIELD
from cgimg.http_managed_schema import _binding_aliases
from cgimg.http_sqlite_backup import _sync
from cgimg.http_inventory import validate_row
from cgimg.http_inventory_sqlite import view as inventory_view
from cgimg.http_sqlite_ledger import LedgerUnavailable, _decode_account

_MAPPED_COLUMNS = {
    "ledger": ("singleton", "ledger_id", "batch_id"),
    "accounts": ("ordinal", "payload", "id", "source_instance", "source_account_id"),
    "aliases": ("account_id", "alias"),
}
_SQLITE_ONLY = {
    "generation_attempts", "managed_generation_evidence", "reservations", "held_aliases",
}
_VERSION_TABLES = {"inventory_epoch", "inventory_sources", "inventory_rows"}


class SnapshotExportError(RuntimeError):
    """The source ledger could not be exported without losing state."""


def _representable_rows(ledger):
    with ledger._transaction() as db:
        tables = {name for name, in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}
        if tables != _MAPPED_COLUMNS.keys() | _SQLITE_ONLY | _VERSION_TABLES:
            raise SnapshotExportError("unsupported_ledger_tables")
        for table, expected in _MAPPED_COLUMNS.items():
            found = tuple(name for name, in db.execute("SELECT name FROM pragma_table_xinfo(?)", (table,)))
            if found != expected:
                raise SnapshotExportError("unsupported_ledger_columns")
        if (db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                or db.execute("PRAGMA foreign_key_check").fetchone() is not None):
            raise SnapshotExportError("ledger_integrity_failed")
        if db.execute("SELECT COUNT(*) FROM ledger").fetchone() != (1,):
            raise SnapshotExportError("ledger_metadata_mismatch")
        # Only use fixed table names in SQL. The ledger cannot supply a label.
        blockers = [table for table in sorted(_SQLITE_ONLY)
                    if db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()]
        if blockers:
            raise SnapshotExportError("unrepresentable_sqlite_state:" + ",".join(blockers))
        rows = []
        for payload, account_id, source, source_account in db.execute("""
            SELECT payload, id, source_instance, source_account_id FROM accounts ORDER BY ordinal
        """):
            row = _decode_account(payload, account_id)
            managed = row.get(MANAGED_FIELD, {})
            if (source, source_account) != (managed.get("source_instance"), managed.get("account_id")):
                raise SnapshotExportError("account_projection_mismatch")
            rows.append(row)
        usage_revisions = {
            (managed["source_instance"], managed["account_id"]): managed.get("usage_revision", 0)
            for row in rows if (managed := row.get(MANAGED_FIELD)) is not None
        }
        try:
            for source, account_id in db.execute("""
                SELECT source_instance, source_account_id FROM accounts WHERE source_instance IS NOT NULL
            """):
                _, counter = inventory_view(db, source, 0)
                versions = db.execute("""
                    SELECT row_revision, usage_revision FROM inventory_rows
                    WHERE source = ? AND account_id = ?
                """, (source, account_id)).fetchone()
                validate_row(versions, counter)
                if usage_revisions.get((source, account_id)) != versions[1]:
                    raise ValueError("Managed usage revision mismatch")
        except (TypeError, ValueError, OverflowError, RecursionError):
            raise SnapshotExportError("managed_inventory_revision_unavailable") from None
        actual_aliases = set(db.execute("SELECT account_id, alias FROM aliases"))
        expected_aliases = {(row[ID_FIELD], alias) for row in rows for alias in _binding_aliases(row)}
        if actual_aliases != expected_aliases:
            raise SnapshotExportError("account_alias_mismatch")
    return rows


def export_isolated_snapshot(ledger, target, *, now=None):
    """Publish a new private V2 snapshot and return its redacted verification report."""
    target = Path(target).absolute()
    if os.path.lexists(target):
        raise SnapshotExportError("target_exists")
    try:
        rows = _representable_rows(ledger)
        payload = json.dumps({"version": CURRENT_VERSION, "accounts": rows}, allow_nan=False)
        with NamedTemporaryFile(dir=target.parent, prefix=".cgimg-export-", suffix=".partial",
                                mode="wb", delete_on_close=False) as temporary:
            temporary.write(payload.encode("ascii"))
            temporary.flush()
            os.fsync(temporary.fileno())
            staged = Path(temporary.name)
            report, readback = _inspect_snapshot(staged, time.time() if now is None else now)
            if not report["ready"]:
                raise SnapshotExportError(",".join(report["blockers"]))
            if report["format"] != "v2" or json.dumps(readback, allow_nan=False) != json.dumps(rows, allow_nan=False):
                raise SnapshotExportError("snapshot_round_trip_mismatch")
            os.link(staged, target)
            try:
                _sync(target.parent, directory=True)
            except OSError:
                target.unlink()
                raise
    except FileExistsError:
        raise SnapshotExportError("target_exists") from None
    except (LedgerUnavailable, OSError, TypeError, ValueError, OverflowError, RecursionError):
        raise SnapshotExportError("isolated_export_failed") from None
    return {**report, "ledger_id": ledger.identity.ledger_id, "batch_id": ledger.identity.batch_id,
            "schema_version": ledger.identity.version}
