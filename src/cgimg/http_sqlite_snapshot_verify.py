"""Compare a stopped SQLite ledger with its retained frozen backup."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re

from cgimg.http_sqlite_ledger import LedgerIdentity, LedgerUnavailable, SqliteLedger


def _identifier(value):
    return '"' + value.replace('"', '""') + '"'


def frozen_state_sha256(ledger):
    """Hash the schema and rows from one read-only SQLite snapshot, including WAL commits."""
    digest = sha256(b"cgimg-frozen-sqlite-v1\n")

    def feed(row):
        digest.update(json.dumps(row, ensure_ascii=True, allow_nan=False).encode("ascii") + b"\n")

    try:
        with ledger._transaction() as db:
            if (db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                    or db.execute("PRAGMA foreign_key_check").fetchone() is not None):
                raise LedgerUnavailable("SQLite snapshot failed integrity checks")
            for kind, name, owner, definition in db.execute("""
                SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY type, name
            """):
                feed(("schema", kind, name, owner, definition))
                if kind == "table":
                    table = _identifier(name)
                    columns = db.execute(f"SELECT * FROM {table} LIMIT 0").description
                    order = ", ".join(f"{_identifier(column[0])} COLLATE BINARY" for column in columns)
                    for row in db.execute(f"SELECT * FROM {table} ORDER BY {order}"):
                        feed(("row", row))
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise LedgerUnavailable("SQLite snapshot data cannot be verified") from None
    return digest.hexdigest()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Explicit ledger or backup directory")
    parser.add_argument("--ledger-id", required=True)
    parser.add_argument("--batch", required=True)
    parser.add_argument("--schema-version", required=True, type=int)
    parser.add_argument("--expect-state-sha256", help="Digest recorded from the trusted backup after freezing writes")
    args = parser.parse_args(argv)
    if args.expect_state_sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", args.expect_state_sha256):
        parser.error("expected state digest must be a lowercase SHA-256")
    identity = LedgerIdentity(args.ledger_id, args.batch, args.schema_version)
    report = {"ledger_id": identity.ledger_id, "batch_id": identity.batch_id, "schema_version": identity.version,
              "state_sha256": None, "state_matches": None, "blockers": []}
    try:
        ledger = SqliteLedger.open_readonly(args.directory, identity)
        report["state_sha256"] = frozen_state_sha256(ledger)
        if args.expect_state_sha256 is not None:
            report["state_matches"] = report["state_sha256"] == args.expect_state_sha256
            if not report["state_matches"]:
                report["blockers"].append("frozen_snapshot_mismatch")
    except LedgerUnavailable:
        report["blockers"].append("frozen_snapshot_unavailable")
    print(json.dumps(report, sort_keys=True))
    return int(bool(report["blockers"]))


if __name__ == "__main__":
    raise SystemExit(main())
