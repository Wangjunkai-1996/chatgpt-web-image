"""Preserve explicitly selected, settled JSON protection as durable SQLite holds."""
from cgimg.http_account_migration import _lease_valid, _paused_historical_unknown
from cgimg.http_accounts import ID_FIELD, MANAGED_FIELD
from cgimg.http_leases import LEASE_FIELD
from cgimg.http_managed_schema import nonblank, safe_int
from cgimg.http_managed_usage import receipt as usage_receipt

LEASE_EVIDENCE_FIELD = "_cgimg_migration_lease"


class SnapshotImportError(RuntimeError):
    """Import could not safely publish an offline candidate."""


def _selected(values, protected=False):
    selected = {}
    width = 3 if protected else 2
    reason = "invalid_protected_lease_selection" if protected else "invalid_historical_hold_selection"
    for item in values:
        if (not isinstance(item, (tuple, list)) or len(item) != width
                or not nonblank(item[0]) or not safe_int(item[-1], 1)
                or protected and not nonblank(item[1]) or item[0] in selected):
            raise SnapshotImportError(reason)
        selected[item[0]] = tuple(item[1:])
    return selected


def _protected_unknown(row, event, lease_id, seq):
    managed, lease = row.get(MANAGED_FIELD, {}), row.get(LEASE_FIELD)
    return (isinstance(managed, dict) and _lease_valid(lease)
            and managed.get("state") in {"ready", "quota_wait"}
            and managed.get("desired_state") == "active"
            and managed.get("terminal_blocked") is False and "pending" not in managed
            and managed.get("usage_balance_uncertain") is True
            and lease.get("id") == lease_id and lease.get("purpose") == "generate"
            and lease.get("possibly_submitted") is True
            and all(lease.get(key, False) is False for key in ("usage_pending", "usage_debited", "submit_rejected"))
            and event.get("seq") == seq and event.get("outcome") == "failure" and event.get("charge") == "unknown"
            and nonblank(lease.get("diagnostic_id")) and isinstance(event.get("diagnostic"), dict)
            and event["diagnostic"].get("id") == lease["diagnostic_id"])


def prepare_holds(report, rows, historical_holds=(), protected_leases=(), *, source_frozen=False):
    """Return exact payload projections, held sequence pairs and original lease IDs."""
    if not historical_holds and not protected_leases:
        if not report["ready"]:
            raise SnapshotImportError(",".join(report["blockers"]))
        return rows, set(), {}
    if source_frozen is not True:
        raise SnapshotImportError("historical_hold_requires_frozen_source")
    allowed = {"uncertain_balance_requires_reconciliation"}
    if protected_leases:
        allowed.add("lease_requires_reconciliation")
    if not report["blockers"] or set(report["blockers"]) - allowed:
        raise SnapshotImportError(",".join(report["blockers"]) or "historical_hold_selection_mismatch")
    historical, protected = _selected(historical_holds), _selected(protected_leases, protected=True)
    if historical.keys() & protected.keys():
        raise SnapshotImportError("protected_lease_selection_mismatch")

    actual_leases = {row.get(ID_FIELD) for row in rows if LEASE_FIELD in row}
    if actual_leases != protected.keys():
        raise SnapshotImportError("protected_lease_selection_mismatch")
    projected, confirmed_historical, confirmed_protected, lease_ids = [], set(), set(), {}
    for row in rows:
        identifier, managed = row.get(ID_FIELD), row.get(MANAGED_FIELD, {})
        if identifier in protected:
            lease_id, seq = protected[identifier]
            events = usage_receipt(managed)["recent_usage"]
            if not events or not _protected_unknown(row, events[-1], lease_id, seq):
                raise SnapshotImportError("protected_lease_evidence_mismatch")
            if LEASE_EVIDENCE_FIELD in row:
                raise SnapshotImportError("protected_lease_evidence_exists")
            # The original snapshot remains unchanged. Older SQLite readers accept
            # this extra payload field and enforce the existing historical hold.
            row = dict(row)
            row[LEASE_EVIDENCE_FIELD] = row.pop(LEASE_FIELD)
            confirmed_protected.add((identifier, seq))
            lease_ids[identifier] = lease_id
        elif managed.get("usage_balance_uncertain") is True:
            events = usage_receipt(managed)["recent_usage"]
            if _paused_historical_unknown(row, managed, events):
                confirmed_historical.add((identifier, events[-1]["seq"]))
        projected.append(row)
    requested_historical = {(identifier, seq) for identifier, (seq,) in historical.items()}
    requested_protected = {(identifier, seq) for identifier, (_lease, seq) in protected.items()}
    if confirmed_protected != requested_protected:
        raise SnapshotImportError("protected_lease_selection_mismatch")
    if (confirmed_historical != requested_historical
            or len(confirmed_historical | confirmed_protected) != report["counts"]["uncertain_balances"]):
        raise SnapshotImportError("historical_hold_selection_mismatch")
    return projected, confirmed_historical | confirmed_protected, lease_ids
