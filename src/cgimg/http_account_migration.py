"""Read-only inspection of an explicitly supplied HTTP account snapshot."""
from collections import Counter
from hashlib import sha256
import json
import math
import os
import stat
import time

from cgimg.auth.store import CURRENT_VERSION, _migrate_if_legacy
from cgimg.http_accounts import ID_FIELD, MANAGED_FIELD, StoreUnavailable, _unique_object
from cgimg.http_leases import LEASE_FIELD, _active
from cgimg.http_managed_schema import nonblank, validate_records
from cgimg.http_managed_usage import receipt as usage_receipt


class _SnapshotIssue(ValueError):
    """Carries a fixed, redacted issue code."""


def _read_snapshot(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise _SnapshotIssue("snapshot_missing") from None
    except OSError:
        raise _SnapshotIssue("snapshot_unreadable") from None
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise _SnapshotIssue("snapshot_not_regular")
        content = stream.read()
        after = os.fstat(stream.fileno())
        if (before.st_mtime_ns, before.st_ctime_ns, before.st_size) != (
            after.st_mtime_ns, after.st_ctime_ns, len(content)
        ):
            raise _SnapshotIssue("snapshot_changed")
    return content


def _object_pairs(pairs):
    try:
        return _unique_object(pairs)
    except ValueError:
        raise _SnapshotIssue("duplicate_json_key") from None


def _non_finite(_):
    raise _SnapshotIssue("non_finite_number")


def _finite_float(value):
    parsed = float(value)
    return parsed if math.isfinite(parsed) else _non_finite(value)


def _rows(content):
    raw = json.loads(content.decode("utf-8"), object_pairs_hook=_object_pairs,
                     parse_constant=_non_finite, parse_float=_finite_float)
    # Escaped lone surrogates pass json.loads but cannot safely be stored in SQLite text.
    json.dumps(raw, ensure_ascii=False).encode("utf-8")
    if not isinstance(raw, dict):
        raise _SnapshotIssue("invalid_snapshot_shape")
    if "version" not in raw:
        if isinstance(raw.get("access_token"), str) and raw["access_token"]:
            return "legacy", _migrate_if_legacy(raw)[0]["accounts"]
        raise _SnapshotIssue("invalid_snapshot_shape")
    if type(raw["version"]) is not int or raw["version"] != CURRENT_VERSION:
        raise _SnapshotIssue("unsupported_snapshot_version")
    if raw.keys() - {"version", "accounts"}:
        raise _SnapshotIssue("unsupported_snapshot_metadata")
    rows = raw.get("accounts")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise _SnapshotIssue("invalid_snapshot_shape")
    return "v2", rows


def _inventory(rows, now):
    counts = Counter(accounts=len(rows), configured_accounts=0, managed_accounts=0,
                     ordinary_accounts_missing_id=0, active_leases=0, expired_leases=0,
                     invalid_leases=0, pending_usage=0, uncertain_balances=0,
                     paused_historical_unknown_balances=0,
                     historical_usage_events=0, historical_successful_images=0,
                     accounts_without_success_checkpoint=0)
    issues, dispatch_ids, source_keys, lease_ids = set(), set(), set(), set()
    for row in rows:
        identifier = row.get(ID_FIELD)
        if nonblank(identifier):
            if identifier in dispatch_ids:
                issues.add("duplicate_dispatch_id")
            dispatch_ids.add(identifier)
        elif MANAGED_FIELD not in row:
            if identifier is not None and not isinstance(identifier, str):
                issues.add("invalid_dispatch_id")
            else:
                counts["ordinary_accounts_missing_id"] += 1

        managed = row.get(MANAGED_FIELD)
        if MANAGED_FIELD in row:
            counts["managed_accounts"] += 1
            if isinstance(managed, dict):
                counts["configured_accounts"] += managed.get("state") != "removed"
                source, account = managed.get("source_instance"), managed.get("account_id")
                if isinstance(source, str) and type(account) is int:
                    if (source, account) in source_keys:
                        issues.add("duplicate_managed_source")
                    source_keys.add((source, account))
                _usage_inventory(row, managed, counts, issues)
        elif str(row.get("access_token") or "").strip():
            counts["configured_accounts"] += 1

        if LEASE_FIELD in row:
            lease = row[LEASE_FIELD]
            if _lease_valid(lease):
                kind = "active_leases" if _active(row, now) else "expired_leases"
                counts[kind] += 1
                if lease["id"] in lease_ids:
                    issues.add("duplicate_lease_id")
                lease_ids.add(lease["id"])
                counts["pending_usage"] += lease.get("usage_pending") is True
            else:
                counts["invalid_leases"] += 1
                issues.add("invalid_lease")
            issues.add("lease_requires_reconciliation")
    try:
        validate_records(rows)
    except (ValueError, KeyError, TypeError, OverflowError, OSError):
        issues.add("invalid_managed_record")
    if counts["ordinary_accounts_missing_id"]:
        issues.add("ordinary_id_mapping_required")
    return dict(counts), sorted(issues)


def _lease_valid(lease):
    if not isinstance(lease, dict) or not nonblank(lease.get("id")):
        return False
    expiry = lease.get("expires")
    try:
        return (type(expiry) in (int, float) and math.isfinite(expiry)
                and all(key not in lease or type(lease[key]) is bool for key in ("usage_pending", "possibly_submitted")))
    except OverflowError:
        return False


def _usage_inventory(row, managed, counts, issues):
    uncertain = managed.get("usage_balance_uncertain")
    if uncertain:
        counts["uncertain_balances"] += 1
        issues.add("uncertain_balance_requires_reconciliation")
    try:
        usage = usage_receipt(managed)
    except (StoreUnavailable, ValueError, KeyError, TypeError, OverflowError, OSError):
        issues.add("invalid_usage_history")
        return
    events = usage["recent_usage"]
    sequences = [event["seq"] for event in events]
    if sequences != sorted(set(sequences)) or any(seq > usage["usage_revision"] for seq in sequences):
        issues.add("invalid_usage_history")
        return
    counts["historical_usage_events"] += len(sequences)
    counts["historical_successful_images"] += usage["successful_images_total"]
    counts["accounts_without_success_checkpoint"] += "successful_images_total" not in managed
    counts["paused_historical_unknown_balances"] += _paused_historical_unknown(row, managed, events)


def _paused_historical_unknown(row, managed, events):
    # The snapshot cannot establish that the former writer exited.
    return (managed.get("usage_balance_uncertain") is True and LEASE_FIELD not in row
            and managed.get("state") == managed.get("desired_state") == "paused"
            and managed.get("terminal_blocked") is False and managed.get("next_check_at") is None
            and "pending" not in managed and bool(events) and events[-1]["charge"] == "unknown")


def _inspect_snapshot(path, now):
    rows = None
    report = {"format": None, "sha256": None, "counts": None, "blockers": []}
    try:
        content = _read_snapshot(path)
        report["sha256"] = sha256(content).hexdigest()
        report["format"], rows = _rows(content)
        report["counts"], report["blockers"] = _inventory(rows, now)
    except _SnapshotIssue as exc:
        report["blockers"] = [str(exc)]
    except (ValueError, RecursionError):
        report["blockers"] = ["invalid_snapshot_json"]
    except OSError:
        report["blockers"] = ["snapshot_unreadable"]
    report["ready"] = not report["blockers"]
    report["empty_pool"] = report["counts"] is not None and report["counts"]["configured_accounts"] == 0
    return report, rows


def preflight_snapshot(path, *, now=None):
    """Inventory one frozen snapshot and return only counts, digest and fixed issue codes."""
    report, _ = _inspect_snapshot(path, time.time() if now is None else now)
    return report
