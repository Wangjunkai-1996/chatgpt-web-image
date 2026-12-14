"""Configure the HTTP ledger and project SQLite management receipts."""
import os
from pathlib import Path
import time

from cgimg.http_account_backend import JSON, SQLITE
from cgimg.http_managed import _current_receipt
from cgimg.http_managed_schema import M, nonblank
from cgimg.http_release import STATE_ENV
from cgimg.http_sqlite_ledger import LedgerIdentity, SqliteLedger, _decode_account


def configured_ledger(backend):
    directory = os.environ.get("CGIMG_HTTP_SQLITE_DIR", "")
    ledger_id = os.environ.get("CGIMG_HTTP_SQLITE_LEDGER_ID", "")
    batch_id = os.environ.get("CGIMG_HTTP_SQLITE_BATCH_ID", "")
    if backend == JSON and not any((directory, ledger_id, batch_id)):
        return None
    if backend == JSON:
        raise RuntimeError("Invalid HTTP account backend configuration")
    if not Path(directory).is_absolute() or not nonblank(ledger_id) or not nonblank(batch_id):
        raise RuntimeError("The SQLite backend requires an absolute directory, ledger ID and batch ID")
    identity = LedgerIdentity(ledger_id, batch_id)
    if backend == SQLITE:
        permit = os.environ.get(STATE_ENV, "")
        if not Path(permit).is_absolute():
            raise RuntimeError("SQLite writes require an absolute CGIMG_HTTP_RELEASE_STATE path")
        return SqliteLedger.open_guarded(directory, identity, permit)
    return SqliteLedger.open_readonly(directory, identity)


def verify(ledger):
    """Recheck the ledger identity and schema without reading account rows."""
    with ledger._transaction():
        pass


def _held_alias_reasons(db, identifiers):
    if not identifiers:
        return {}
    parameters = ",".join("?" for _ in identifiers)
    return dict(db.execute(f"""
        SELECT h.alias, CASE WHEN r.maintenance_claimed_at IS NULL THEN 'generation_lease' ELSE 'maintenance_lease' END
        FROM aliases AS a
        JOIN held_aliases AS h ON h.alias = a.alias
        JOIN reservations AS r ON r.account_id = h.account_id
        WHERE a.account_id IN ({parameters})
    """, identifiers))


def query(ledger, source, account=None, after=0, limit=100):
    """Project current receipts from one read transaction and indexed alias lookups."""
    with ledger._transaction() as db:
        if account is not None:
            raw = db.execute("""
                SELECT id, payload FROM accounts WHERE source_instance = ? AND source_account_id = ?
            """, (source, account)).fetchall()
        else:
            raw = db.execute("""
                SELECT id, payload FROM accounts WHERE source_instance = ? AND source_account_id > ?
                ORDER BY source_account_id LIMIT ?
            """, (source, after, limit + 1)).fetchall()
        selected = raw[:limit]
        held = _held_alias_reasons(db, tuple(identifier for identifier, _ in selected))
        now = time.time()
    page = [_decode_account(payload, identifier) for identifier, payload in selected]
    receipts = [_current_receipt(row, (), now, {}, held_aliases=held) for row in page]
    if account is not None:
        return {"row": receipts[0] if receipts else None}
    return {"rows": receipts,
            "next_after_account_id": page[-1][M]["account_id"] if len(raw) > limit else None}
