"""Managed account commands and current receipts."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import time
import uuid

from cgimg import http_accounts as store, http_leases as leases, http_managed_usage as usage
from cgimg import http_inventory_json as inventory
from cgimg.http_account_lock_timing import measure_pool_timing
from cgimg.http_image_cooldown import active_until
from cgimg.http_managed_lease import (can_finish, claim_generation, claim_maintenance, mark_submit,
                                    may_have_submitted, open_work, release, rotate, snapshot)
from cgimg.http_managed_outcome import (UpstreamIssue, complete_maintenance, complete_validation,
                                       generated, record_issue)
from cgimg.http_managed_schema import (INSTANCE, L, M, MAX_INT, OBSERVATION_CODES, RECEIPT_FIELDS,
                                       TERMINAL_ENDPOINTS, ProtocolError, _binding_aliases, _clear_quota, _duplicates,
                                       _wipe, nonblank, receipt, safe_int, timestamp, validate_command,
                                       validate_records)
from cgimg.http_quota_freshness import (
    active_binding, maintenance_due, quota_checked_at, rate_limit_check_at,
)


def _lease_deadlines(rows, now):
    deadlines = {}
    for row in rows:
        if not leases._active(row, now):
            continue
        lease = row.get(L)
        expires = lease.get("expires") if isinstance(lease, dict) else None
        valid = type(expires) in (int, float) and math.isfinite(expires)
        for alias in _binding_aliases(row):
            previous = deadlines.get(alias, 0)
            deadlines[alias] = max(previous, expires) if previous is not None and valid else None
    return deadlines


def _current_receipt(row, now, aliases_to_reasons, *, deadlines=None, held_aliases=None):
    from cgimg.http_capacity import dispatch_block_reason

    m = row[M]
    result = receipt(m)
    if not active_binding(m):
        return result
    if until := active_until(m, now):
        result["cooldown_until"] = until
    checked = quota_checked_at(m)
    if checked:
        result["quota_checked_at"] = checked
    held = {held_aliases.get(alias) for alias in _binding_aliases(row)} if held_aliases else set()
    hold_reason = next((reason for reason in ("maintenance_lease", "generation_lease") if reason in held), None)
    reason = dispatch_block_reason(row, now, aliases_to_reasons) or hold_reason
    if reason:
        result["dispatch_block_reason"] = reason
    due = maintenance_due(row, now)
    if due or result["quota_remaining"] is None:
        # SQLite keeps unresolved reservations held even after their original expiry.
        if hold_reason:
            return result
        if deadlines:
            for alias in _binding_aliases(row):
                expires = deadlines.get(alias, 0)
                if expires is None:
                    return result
                due = max(due, expires)
        # An absent deadline must not become a new timestamp on every page read.
        if due:
            result["quota_recheck_not_before"] = timestamp(due)
    return result


def snapshot_revision(source, receipts):
    payload = json.dumps(["cgimg-managed-snapshot-v1", source, receipts], sort_keys=True,
                         ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def _versioned_receipt(result, versions):
    result.update(row_revision=versions[0], usage_revision=versions[1])
    return result


def _json_view(metadata, rows, source, now):
    try:
        inventory.validate(metadata, rows)
        return inventory.view(metadata, source, now)
    except ValueError:
        raise store.StoreUnavailable("Managed inventory revision unavailable") from None


def query(source, account=None, after=0, limit=100):
    from cgimg.http_capacity import dispatch_lease_reasons

    # Atomic replacement gives the reader one complete snapshot without creating a lock file.
    with measure_pool_timing("query_managed_accounts"):
        rows, metadata = store._read_snapshot()
        now = time.time()
    aliases = dispatch_lease_reasons(rows, now)
    deadlines = _lease_deadlines(rows, now)
    source_rows = sorted((row for row in rows if M in row and row[M]["source_instance"] == source),
                         key=lambda row: row[M]["account_id"])
    envelope, versions = _json_view(metadata, rows, source, now)

    def render(row):
        return _versioned_receipt(_current_receipt(row, now, aliases, deadlines=deadlines),
                                  versions[str(row[M]["account_id"])])

    if account is not None:
        row = next((row for row in source_rows if row[M]["account_id"] == account), None)
        return {**envelope, "row": render(row) if row else None}
    return _list_page(envelope, source, [render(row) for row in source_rows], after, limit)


def _list_page(envelope, source, receipts, after, limit):
    page = [row for row in receipts if row["account_id"] > after]
    if after and not page:
        raise ProtocolError(409, "inventory_page_unavailable")
    return {**envelope, "rows": page[:limit],
            "next_after_account_id": page[limit - 1]["account_id"] if len(page) > limit else None,
            "snapshot_revision": snapshot_revision(source, receipts)}


def _check_epoch(command, inventory_revision):
    expected = command.get("expected_inventory_epoch")
    if expected is not None and expected != inventory_revision.partition(":")[0]:
        raise ProtocolError(409, "inventory_epoch_changed")


def _digest(source, account, command, key):
    try:
        command = {k: v for k, v in command.items() if k != "expected_inventory_epoch"}
        canonical = json.dumps([source, account, command], sort_keys=True, ensure_ascii=False,
                               separators=(",", ":")).encode()
        return hmac.new(key, canonical, hashlib.sha256).hexdigest()
    except (ValueError, UnicodeError):
        raise ProtocolError(422, "invalid_payload") from None


def _is_command_replay(row, command, fingerprint):
    m = row[M] if row else {}
    revision, operation = command["managed_revision"], command["operation_id"]
    current = m.get("accepted_revision", 0)
    if revision < current:
        raise ProtocolError(409, "stale_revision")
    if revision == current:
        if operation != m["operation_id"] or not hmac.compare_digest(m["digest"], fingerprint):
            raise ProtocolError(409, "operation_conflict")
        return True
    if operation == m.get("operation_id"):
        raise ProtocolError(409, "operation_conflict")
    if m.get("terminal_blocked") and command["desired_state"] != "removed":
        raise ProtocolError(409, "terminal_binding")
    return False


def _apply_command(source, account_id, row, command, fingerprint, now):
    if row is None:
        m = dict.fromkeys(RECEIPT_FIELDS)
        m.update(source_instance=source, account_id=account_id, active_revision=0,
                 credential_revision=0, terminal_blocked=False)
        row = {store.ID_FIELD: uuid.uuid4().hex, M: m}
    m = row[M]
    revision, operation, state = (command[k] for k in ("managed_revision", "operation_id", "desired_state"))
    m.update(accepted_revision=revision, operation_id=operation, desired_state=state,
             permanent=command["permanent"], digest=fingerprint, failures=0, quota_failures=0)
    m.pop("pending", None)
    cooldown = rate_limit_check_at(m, now)
    m["next_check_at"] = cooldown if state == "active" else None
    cancelled = None
    if state == "active":
        m.update(pending=dict(command["credentials"]), validation_requested_at=timestamp(now))
        if cooldown is None:
            m["observation"] = None
        # A newer candidate will never activate through an earlier validation lease.
        lease = row.get(L, {})
        if isinstance(lease, dict) and lease.get("purpose") == "validate":
            row.pop(L)
            cancelled = (row[store.ID_FIELD], lease.get("id"))
        m["state"] = "draining" if leases._active(row, now) else "pending_validation"
    else:
        revoked = row.pop(L, None)
        if isinstance(revoked, dict):
            usage.settle(m, revoked, "lease_revoked")
            cancelled = (row[store.ID_FIELD], revoked.get("id"))
        m.update(active_revision=revision, state=state)
        if state == "removed":
            _wipe(row)
            _clear_quota(m)
            m["terminal_blocked"] |= command["permanent"]
    return row, cancelled


def _candidate_credentials(command):
    candidate = command["credentials"]
    return {**candidate, "email": candidate["expected_email"].strip()}


def receive(source, account_id, command, key, cancel=lambda *_: None, *, envelope=False):
    from cgimg.http_capacity import dispatch_lease_reasons

    fingerprint = _digest(source, account_id, command, key)
    cancelled = None
    with store._locked(operation="receive_managed_account"):
        rows, metadata = store._read_snapshot()
        now = time.time()
        if command.get("expected_inventory_epoch") is not None:
            version, _ = _json_view(metadata, rows, source, now)
            _check_epoch(command, version["inventory_revision"])
        row = next((r for r in rows if M in r and r[M]["source_instance"] == source
                    and r[M]["account_id"] == account_id), None)
        if _is_command_replay(row, command, fingerprint):
            status = 200
        else:
            if command["desired_state"] == "active" and _duplicates(rows, row, _candidate_credentials(command)):
                raise ProtocolError(409, "binding_conflict")
            updated, cancelled = _apply_command(source, account_id, row, command, fingerprint, now)
            if row is None:
                rows.append(updated)
            row = updated
            metadata = store._save_all(rows)
            status = 202
        version, revisions = _json_view(metadata, rows, source, now)
        result = _versioned_receipt(
            _current_receipt(row, now, dispatch_lease_reasons(rows, now), deadlines=_lease_deadlines(rows, now)),
            revisions[str(account_id)],
        )
    if cancelled:
        cancel(*cancelled)
    return status, {**version, "row": result} if envelope else result
