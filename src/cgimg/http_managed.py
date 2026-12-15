"""Managed account commands and current receipts."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import time
import uuid

from cgimg import http_accounts as store, http_leases as leases, http_managed_usage as usage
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
    active_binding, maintenance_due, needs_quota_recheck, quota_checked_at, rate_limit_check_at, stale_since,
)


def _current_receipt(row, rows, now, aliases_to_reasons, *, held_aliases=None):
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
    if (reason in {"quota_unknown", "quota_stale"} or needs_quota_recheck(row, now)
            or stale_since(m, now) is not None):
        result.update(state="quota_wait", quota_remaining=None)
    due = maintenance_due(row, now)
    if due or result["quota_remaining"] is None:
        # SQLite keeps unresolved reservations held even after their original expiry.
        if hold_reason:
            return result
        aliases = _binding_aliases(row)
        for other in rows:
            if leases._active(other, now) and aliases & _binding_aliases(other):
                lease = other.get(L)
                expires = lease.get("expires") if isinstance(lease, dict) else None
                if type(expires) not in (int, float) or not math.isfinite(expires):
                    return result
                due = max(due, expires)
        result["quota_recheck_not_before"] = timestamp(due or now)
    return result


def snapshot_revision(source, receipts):
    payload = json.dumps(["cgimg-managed-snapshot-v1", source, receipts], sort_keys=True,
                         ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def query(source, account=None, after=0, limit=100):
    from cgimg.http_capacity import dispatch_lease_reasons

    # Atomic replacement gives the reader one complete snapshot without creating a lock file.
    with measure_pool_timing("query_managed_accounts"):
        rows = store._read_all(migrate=False)
        now = time.time()
    aliases = dispatch_lease_reasons(rows, now)
    source_rows = sorted((row for row in rows if M in row and row[M]["source_instance"] == source),
                         key=lambda row: row[M]["account_id"])
    if account is not None:
        row = next((row for row in source_rows if row[M]["account_id"] == account), None)
        return {"row": _current_receipt(row, rows, now, aliases) if row else None}
    receipts = [_current_receipt(row, rows, now, aliases) for row in source_rows]
    page = [(row, receipt) for row, receipt in zip(source_rows, receipts) if row[M]["account_id"] > after]
    return {"rows": [receipt for _, receipt in page[:limit]],
            "next_after_account_id": page[limit - 1][0][M]["account_id"] if len(page) > limit else None,
            "snapshot_revision": snapshot_revision(source, receipts)}


def _digest(source, account, command, key):
    try:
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


def receive(source, account_id, command, key, cancel=lambda *_: None):
    from cgimg.http_capacity import dispatch_lease_reasons

    fingerprint = _digest(source, account_id, command, key)
    with store._locked(operation="receive_managed_account"):
        rows = store._read_all()
        row = next((r for r in rows if M in r and r[M]["source_instance"] == source
                    and r[M]["account_id"] == account_id), None)
        if _is_command_replay(row, command, fingerprint):
            now = time.time()
            return 200, _current_receipt(row, rows, now, dispatch_lease_reasons(rows, now))
        if command["desired_state"] == "active" and _duplicates(rows, row, _candidate_credentials(command)):
            raise ProtocolError(409, "binding_conflict")
        updated, cancelled = _apply_command(source, account_id, row, command, fingerprint, time.time())
        if row is None:
            rows.append(updated)
        store._save_all(rows)
        result = receipt(updated[M])
    if cancelled:
        cancel(*cancelled)
    return 202, result
