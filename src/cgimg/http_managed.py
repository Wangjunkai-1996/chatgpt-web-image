"""Managed account commands and current receipts."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid

from cgimg import http_accounts as store, http_leases as leases, http_managed_usage as usage
from cgimg.http_managed_lease import (can_finish, claim_generation, claim_maintenance, mark_submit,
                                    may_have_submitted, open_work, release, rotate, snapshot)
from cgimg.http_managed_outcome import (UpstreamIssue, complete_maintenance, complete_validation,
                                       generated, record_issue)
from cgimg.http_managed_schema import (INSTANCE, L, M, MAX_INT, OBSERVATION_CODES, RECEIPT_FIELDS,
                                       TERMINAL_ENDPOINTS, ProtocolError, _clear_quota, _duplicates,
                                       _wipe, nonblank, receipt, safe_int, timestamp, validate_command,
                                       validate_records)


def query(source, account=None, after=0, limit=100):
    with store._locked():
        rows = [row[M] for row in store._read_all(migrate=False)
                if M in row and row[M]["source_instance"] == source]
    if account is not None:
        return {"row": next((receipt(m) for m in rows if m["account_id"] == account), None)}
    rows = sorted((m for m in rows if m["account_id"] > after), key=lambda m: m["account_id"])
    return {"rows": [receipt(m) for m in rows[:limit]],
            "next_after_account_id": rows[limit - 1]["account_id"] if len(rows) > limit else None}


def _digest(source, account, command, key):
    canonical = json.dumps([source, account, command], sort_keys=True, ensure_ascii=False,
                           separators=(",", ":")).encode()
    return hmac.new(key, canonical, hashlib.sha256).hexdigest()


def receive(source, account_id, command, key, cancel=lambda *_: None):
    try:
        fingerprint = _digest(source, account_id, command, key)
    except (ValueError, UnicodeError):
        raise ProtocolError(422, "invalid_payload") from None
    cancelled = None
    with store._locked():
        rows = store._read_all()
        row = next((r for r in rows if M in r and r[M]["source_instance"] == source
                    and r[M]["account_id"] == account_id), None)
        m = row[M] if row else {}
        revision, operation, state = (command[k] for k in ("managed_revision", "operation_id", "desired_state"))
        current = m.get("accepted_revision", 0)
        if revision < current:
            raise ProtocolError(409, "stale_revision")
        if revision == current:
            if operation != m["operation_id"] or not hmac.compare_digest(m["digest"], fingerprint):
                raise ProtocolError(409, "operation_conflict")
            return 200, receipt(m)
        if operation == m.get("operation_id"):
            raise ProtocolError(409, "operation_conflict")
        if m.get("terminal_blocked") and state != "removed":
            raise ProtocolError(409, "terminal_binding")
        if state == "active":
            candidate = command["credentials"]
            aliases = {**candidate, "email": candidate["expected_email"].strip()}
            if _duplicates(rows, row, aliases):
                raise ProtocolError(409, "binding_conflict")
        if row is None:
            m = dict.fromkeys(RECEIPT_FIELDS)
            m.update(source_instance=source, account_id=account_id, accepted_revision=0,
                     operation_id=str(uuid.uuid4()), desired_state="removed", permanent=False,
                     active_revision=0, credential_revision=0, terminal_blocked=False,
                     state="removed", failures=0, digest="0" * 64)
            row = {store.ID_FIELD: uuid.uuid4().hex, M: m}
            rows.append(row)
        m.update(accepted_revision=revision, operation_id=operation, desired_state=state,
                 permanent=command["permanent"], digest=fingerprint, failures=0, quota_failures=0)
        m.pop("pending", None)
        m["next_check_at"] = None
        if state == "active":
            m.update(pending=dict(candidate), observation=None)
            # A newer candidate will never activate through an earlier validation lease.
            lease = row.get(L, {})
            if isinstance(lease, dict) and lease.get("purpose") == "validate":
                row.pop(L)
                cancelled = (row[store.ID_FIELD], lease.get("id"))
            m["state"] = "draining" if leases._active(row, time.time()) else "pending_validation"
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
        store._save_all(rows)
        result = receipt(m)
    if cancelled:
        cancel(*cancelled)
    return 202, result
