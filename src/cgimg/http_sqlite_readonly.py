"""Configure the HTTP ledger and project SQLite management receipts."""
import os
from pathlib import Path
import time

from cgimg.http_account_backend import JSON, SQLITE
from cgimg import http_inventory_sqlite as inventory
from cgimg.http_inventory import validate_row
from cgimg.http_managed import _current_receipt, _list_page, _versioned_receipt
from cgimg.http_managed_schema import M, MAX_INT, nonblank, safe_int, timestamp
from cgimg.http_release import STATE_ENV
from cgimg.http_sqlite_ledger import LedgerIdentity, LedgerUnavailable, SqliteLedger, _decode_account

_STATISTICS_TIMEOUT = 3.0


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


def statistics(ledger, source):
    """Aggregate recorded balances in one read snapshot, independent of live eligibility."""
    deadline = time.monotonic() + _STATISTICS_TIMEOUT
    with ledger._transaction() as db:
        as_of = timestamp(timespec="milliseconds")
        db.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
        try:
            accounts, recorded, unknown = db.execute("""
                WITH balances AS (
                    SELECT CASE WHEN json_type(payload, '$._cgimg_managed.quota_remaining') = 'integer'
                               AND json_extract(payload, '$._cgimg_managed.quota_remaining') BETWEEN 0 AND ?
                               AND coalesce(json_type(payload, '$._cgimg_managed.usage_balance_uncertain'), 'false') = 'false'
                           THEN json_extract(payload, '$._cgimg_managed.quota_remaining') END AS quota
                    FROM accounts
                    WHERE source_instance = ?
                      AND json_extract(payload, '$._cgimg_managed.state') IS NOT 'removed'
                      AND json_extract(payload, '$._cgimg_managed.desired_state') IS NOT 'removed'
                )
                SELECT count(*), coalesce(sum(quota), 0), count(*) - count(quota) FROM balances
            """, (MAX_INT, source)).fetchone()
        finally:
            db.set_progress_handler(None, 0)
        if time.monotonic() >= deadline or not safe_int(recorded):
            raise LedgerUnavailable("SQLite statistics unavailable")
    return {"source_instance": source, "as_of": as_of, "accounts": accounts,
            "recorded_quota": recorded, "unknown_quota": unknown}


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


def _query_view(db, source, now, account=None, after=0, limit=100):
    try:
        envelope, counter = inventory.view(db, source, now)
        condition, args = ("AND a.source_account_id = ?", (source, account)) if account is not None else ("", (source,))
        rows = db.execute(f"""
            SELECT a.id, a.payload, r.row_revision, r.usage_revision FROM accounts AS a
            LEFT JOIN inventory_rows AS r ON r.source = a.source_instance AND r.account_id = a.source_account_id
            WHERE a.source_instance = ? {condition} ORDER BY a.source_account_id
        """, args).fetchall()
        held = _held_alias_reasons(db, tuple(identifier for identifier, *_ in rows))
        receipts = []
        for identifier, payload, row_revision, usage_revision in rows:
            row = _decode_account(payload, identifier)
            versions = validate_row((row_revision, usage_revision), counter)
            if row[M].get("usage_revision", 0) != versions[1]:
                raise ValueError("Managed usage revision mismatch")
            receipts.append(_versioned_receipt(
                _current_receipt(row, now, {}, held_aliases=held),
                versions,
            ))
    except ValueError:
        raise LedgerUnavailable("SQLite managed inventory unavailable") from None
    if account is not None:
        return {**envelope, "row": receipts[0] if receipts else None}
    return _list_page(envelope, source, receipts, after, limit)


def query(ledger, source, account=None, after=0, limit=100):
    """Project current receipts from one read transaction and indexed alias lookups."""
    with ledger._transaction() as db:
        return _query_view(db, source, time.time(), account, after, limit)
