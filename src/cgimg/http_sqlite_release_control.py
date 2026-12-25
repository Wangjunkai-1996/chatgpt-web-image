"""SQLite release status and durable admission stop for the live instance."""
import fcntl
from hashlib import sha256
import json
import time
from uuid import uuid4


def socket_scope(gate):
    """Bind local control traffic to the complete ledger target."""
    if gate._target is None:
        return []
    target = json.dumps(gate._target, sort_keys=True, separators=(",", ":")).encode("ascii")
    return ["sqlite", sha256(target).hexdigest()]


def ledger_activity(ledger, *, include_balances=True):
    with ledger._transaction() as db:
        generations, maintenance, historical, unknown, refresh, expired, conflicts = db.execute("""
            SELECT COUNT(r.attempt_id),
                   COUNT(r.maintenance_claimed_at),
                   COUNT(r.historical_seq),
                   COUNT(*) FILTER (WHERE r.attempt_id IS NULL AND r.maintenance_claimed_at IS NULL
                                    AND r.historical_seq IS NULL),
                   COUNT(*) FILTER (WHERE g.refresh_intent_at IS NOT NULL AND g.refresh_completed_at IS NULL),
                   COUNT(*) FILTER (WHERE g.expires_at <= ?),
                   COUNT(*) FILTER (WHERE e.conflicted = 1)
            FROM reservations AS r LEFT JOIN generation_attempts AS g ON g.id = r.attempt_id
            LEFT JOIN managed_generation_evidence AS e ON e.attempt_id = g.id
        """, (time.time(),)).fetchone()
        uncertain = None
        if include_balances:
            uncertain, = db.execute("""
                SELECT COUNT(*) FROM accounts WHERE json_extract(payload, '$._cgimg_managed.usage_balance_uncertain') = 1
            """).fetchone()
    return {"generation_reservations": generations, "maintenance_reservations": maintenance,
            "historical_holds": historical, "unclassified_reservations": unknown,
            "expired_generation_reservations": expired, "evidence_conflicts": conflicts,
            "uncertain_refreshes": refresh, "uncertain_balances": uncertain}


def start_drain(ledger, *, revision):
    gate = ledger._write_gate
    with gate._locked(fcntl.LOCK_EX):
        current = gate._read()
        if current.get("mode") != "running" or current.get("revision") != revision:
            raise ValueError("HTTP release state has changed or is unavailable")
        with ledger._transaction():
            pass
        updated = {**current, "mode": "draining", "revision": uuid4().hex}
        gate._publish_locked(updated)
    return updated["revision"]
