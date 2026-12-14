"""Passive generation accounting within the managed account store's existing lock."""
from datetime import UTC, datetime
import time
from uuid import uuid4

from cgimg import http_accounts as store, http_diagnostics as diag, http_leases as leases
from cgimg import http_image_cooldown as cooldown
from cgimg.http_image_trace import request_id
from cgimg.http_managed_schema import L, M, OBSERVATION_CODES, OBSERVATION_STAGES, _epoch, safe_int
from cgimg.http_quota_freshness import needs_quota_recheck, quota_block_reason, require_quota_recheck

HISTORY_LIMIT = 64
RANGE_LIMIT = 256
LOCAL_CODES = diag.LOCAL_CODES


def advance(m):
    revision = m.get("usage_revision", 0) + 1
    if not safe_int(revision, 1):
        raise store.StoreUnavailable("Usage revision exhausted")
    m["usage_revision"] = revision
    return revision


def observe_quota(m, remaining, reset, total, *, now=None):
    old_reset = m["quota_reset_at"]
    old_total = m.get("quota_total")
    if (total is None and reset and reset == old_reset and _epoch(reset) > (time.time() if now is None else now)
            and old_total is not None and remaining is not None and remaining <= old_total):
        total = old_total
    changed_basis = old_reset != reset or old_total != total
    balance_increased = (remaining is not None and m["quota_remaining"] is not None
                         and remaining > m["quota_remaining"])
    if changed_basis or balance_increased:
        m["cycle_success_ranges"] = []
        # The same displayed reset can survive a changed total or corrected balance.
        # Old attempts remain visible, but their numeric slots are no longer comparable.
        for event in m.get("recent_usage", ()):
            if event.get("cycle_reset_at") == reset:
                event.pop("slot", None)
    m.update(quota_total=total, quota_remaining=remaining, quota_reset_at=reset)
    m.pop("usage_balance_uncertain", None)
    advance(m)


def begin(m, lease, now):
    lease["usage_pending"] = True
    lease["diagnostic_id"] = uuid4().hex
    set_quota_slot(m, lease, now)


def set_quota_slot(m, lease, now):
    lease.pop("usage_cycle", None)
    lease.pop("usage_slot", None)
    reset = m.get("quota_reset_at")
    if reset and _epoch(reset) > now:
        lease["usage_cycle"] = reset
        total, remaining = m.get("quota_total"), m["quota_remaining"]
        if total is not None and remaining and remaining <= total and not m.get("usage_balance_uncertain"):
            lease["usage_slot"] = total - remaining + 1


def note_issue(lease, issue):
    if lease and lease.get("usage_pending") and "usage_error" not in lease:
        if issue.code in OBSERVATION_CODES and issue.stage in OBSERVATION_STAGES:
            error = {"code": issue.code, "stage": issue.stage}
            if safe_int(issue.status, 100) and issue.status <= 599:
                error["http_status"] = issue.status
            lease["usage_error"] = error


def _add_success(m, slot):
    ranges = m.setdefault("cycle_success_ranges", [])
    if ranges and slot == ranges[-1][1] + 1:
        ranges[-1][1] = slot
    elif not ranges or slot > ranges[-1][1]:
        ranges.append([slot, slot])
        del ranges[:-RANGE_LIMIT]


def _successful_images(m):
    # Older writers preserve these fields but only append to the rolling event log.
    total = m.get("successful_images_total", 0)
    through = m.get("successful_images_through_seq", 0)
    if (("successful_images_total" in m) != ("successful_images_through_seq" in m)
            or not safe_int(through) or through > m.get("usage_revision", 0)
            or not safe_int(total) or total > through):
        raise store.StoreUnavailable("Invalid successful image counter")
    events = m.get("recent_usage", [])
    return total + sum(e["outcome"] == "success" for e in events if e["seq"] > through)


def settle(m, lease, code=None, *, ended_at=None, work=None, exit_code=None, report_failure=True):
    if not lease or not lease.pop("usage_pending", False):
        return False
    now = time.time() if ended_at is None else ended_at
    at = datetime.fromtimestamp(now, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    total = _successful_images(m)
    event = {"seq": advance(m), "at": at, "outcome": "failure" if code else "success"}
    if correlation := request_id(getattr(work, "sub2api_request_id", None)):
        event["sub2api_request_id"] = correlation
    cycle = lease.get("usage_cycle")
    if cycle and _epoch(cycle) > now and cycle == m.get("quota_reset_at"):
        event["cycle_reset_at"] = cycle
        if "usage_slot" in lease:
            event["slot"] = lease["usage_slot"]
    qualifying_timeout = False
    if code:
        diagnostic, status = diag.failure(lease, code, work, exit_code, report=report_failure)
        # Older readers validate the legacy enums and ignore the optional detail.
        event.update(lease.get("usage_error") or {
            "stage": diagnostic["stage"] if diagnostic["stage"] in OBSERVATION_STAGES else "generate",
            "code": diagnostic["code"] if diagnostic["code"] in LOCAL_CODES | OBSERVATION_CODES
            else "no_image" if code == "no_image" else "worker_failed"})
        event["diagnostic"] = diagnostic
        if status is not None:
            event["http_status"] = status
        if lease.get("submit_rejected"):
            event["charge"] = "unused"
            event.pop("slot", None)
        elif lease.get("usage_debited"):
            event["charge"] = "used"
        else:
            event["charge"] = "unknown" if lease["possibly_submitted"] else "unused"
        if event["charge"] == "unknown":
            event.pop("slot", None)
            require_quota_recheck(m, now)
            qualifying_timeout = diag.poll_timeout_after_tool(work, diagnostic)
    else:
        event["charge"] = "used"
        if "slot" in event:
            _add_success(m, event["slot"])
    cooldown.record(m, event, now, qualifying_timeout=qualifying_timeout)
    events = m.setdefault("recent_usage", [])
    events.append(event)
    del events[:-HISTORY_LIMIT]
    m["successful_images_total"] = total + (event["outcome"] == "success")
    m["successful_images_through_seq"] = event["seq"]
    m["last_used_at"] = at
    return True


def _current_generation(m, lease, work, now):
    expires = lease.get("expires")
    # _active treats malformed deadlines as busy; that is not proof of a live attempt.
    return (type(expires) in (int, float) and now < expires < float("inf")
            and lease.get("purpose") == "generate" and lease.get("usage_pending") is True
            and not lease.get("usage_debited") and m["desired_state"] == "active"
            and not m["terminal_blocked"] and m["accepted_revision"] == work.accepted_revision
            and m["operation_id"] == work.operation_id)


def _auth_rejected_before_submit(m, lease, work):
    issue, observation = lease.get("usage_error"), m.get("observation")
    if not isinstance(issue, dict) or not isinstance(observation, dict):
        return False
    # The child may have refreshed credentials; its durable observation, rather
    # than the parent's older credential revision, identifies the rejected token.
    return (lease.get("possibly_submitted") is False and not lease.get("submit_rejected")
            and m["state"] == "reauth_required"
            and issue.get("http_status") == 401 and issue.get("stage") == "generate"
            and issue.get("code") in {"upstream_401", "token_revoked"}
            and observation.get("kind") == "auth_invalid"
            and observation.get("source_endpoint") == "web_generation"
            and observation.get("managed_revision") == work.active_revision
            and observation.get("credential_revision") == m["credential_revision"]
            and observation.get("checked_at") == m["checked_at"]
            and all(observation.get(key) == issue.get(key) for key in ("http_status", "stage", "code")))


def _quota_rejected_after_submit(m, lease, work):
    issue, observation = lease.get("usage_error"), m.get("observation")
    return (lease.get("possibly_submitted") is True and lease.get("submit_rejected") is True
            and m["state"] == "quota_wait"
            and issue == {"stage": "generate", "http_status": 429, "code": "quota_exhausted"}
            and isinstance(observation, dict) and observation["kind"] == "rate_limit"
            and observation["source_endpoint"] == "web_generation"
            and observation["managed_revision"] == work.active_revision
            and observation["credential_revision"] == m["credential_revision"]
            and observation["checked_at"] == m["checked_at"]
            and all(observation.get(key) == value for key, value in issue.items()))


def finish(work, code=None, *, exit_code=None, require_unsubmitted=False):
    if work.purpose != "generate":
        return
    with store._locked(operation="finish_generation"):
        rows = store._read_all()
        _, row = store._find(rows, work.account_id)
        lease = row.get(L)
        if (not lease or lease.get("id") != work.lease_id or
                not lease.get("usage_pending") or row[M]["active_revision"] != work.active_revision):
            if code is None:
                # A stop raced with stdout validation. Its revocation already finalized this attempt.
                raise RuntimeError("Managed worker lease was revoked")
            return "revoked"
        now = time.time()
        live = leases._active(row, now)
        if code is None and not live:
            raise RuntimeError("Managed worker lease expired")
        m = row[M]
        current = _current_generation(m, lease, work, now)
        unsubmitted = current and lease.get("possibly_submitted") is False and not lease.get("submit_rejected")
        failed_worker = current and code == "worker_failed" and type(exit_code) is int and exit_code == 1
        auth_rejected = failed_worker and _auth_rejected_before_submit(m, lease, work)
        quota_rejected = failed_worker and _quota_rejected_after_submit(m, lease, work)
        settle(m, lease, code, ended_at=now, work=work, exit_code=exit_code)
        # A failed child can exit normally with an empty or malformed response
        # after submission. Only the durable submission flag survives restart.
        if (code is None or lease.get("submit_rejected") or lease.get("usage_debited")
                or (not lease["possibly_submitted"] and code not in {"worker_timeout", "worker_interrupted"})):
            del row[L]
            if row[M]["state"] == "draining":
                row[M]["state"] = "pending_validation"
        store._save_all(rows)
        if auth_rejected:
            return "auth_rejected"
        if quota_rejected:
            return "quota_rejected"
        if require_unsubmitted and not unsubmitted:
            return "unconfirmed"
        return "retained" if L in row else "released"


def _safe_time(value):
    if not isinstance(value, str) or len(value) > 30 or not value.endswith("Z"):
        return False
    try:
        datetime.fromisoformat(value)
        return True
    except ValueError:
        return False


def _safe_event(event):
    if not isinstance(event, dict) or not safe_int(event.get("seq"), 1) or not _safe_time(event.get("at")):
        return False
    if "cycle_reset_at" in event and not _safe_time(event["cycle_reset_at"]):
        return False
    if "slot" in event and ("cycle_reset_at" not in event or not safe_int(event["slot"], 1)):
        return False
    if event.get("outcome") == "success":
        return event.get("charge") == "used" and not (event.keys() & {"stage", "code", "http_status"})
    status = event.get("http_status")
    return (event.get("outcome") == "failure" and event.get("charge") in ("used", "unused", "unknown")
            and (event["charge"] != "unknown" or "slot" not in event)
            and event.get("stage") in OBSERVATION_STAGES and event.get("code") in OBSERVATION_CODES | LOCAL_CODES
            and (status is None or safe_int(status, 100) and status <= 599))


def receipt(m):
    # Local lease IDs and arbitrary error data must never leave the account store.
    total, last = m.get("quota_total"), m.get("last_used_at")
    events, ranges = m.get("recent_usage", []), m.get("cycle_success_ranges", [])
    revision = m.get("usage_revision", 0)
    if not (safe_int(revision) and (total is None or safe_int(total))
            and (last is None or _safe_time(last)) and isinstance(events, list)
            and len(events) <= HISTORY_LIMIT and all(_safe_event(event) for event in events)
            and isinstance(ranges, list) and len(ranges) <= RANGE_LIMIT):
        raise store.StoreUnavailable("Invalid usage snapshot")
    previous_end = 0
    for pair in ranges:
        if not (isinstance(pair, list) and len(pair) == 2 and total is not None
                and safe_int(pair[0], previous_end + 1) and safe_int(pair[1], pair[0]) and pair[1] <= total):
            raise store.StoreUnavailable("Invalid usage slots")
        previous_end = pair[1]
    fields = ("seq", "at", "outcome", "charge", "cycle_reset_at", "slot", "stage", "code", "http_status")
    public_events = []
    for event in events:
        public = {key: event[key] for key in fields if key in event}
        if correlation := request_id(event.get("sub2api_request_id")):
            public["sub2api_request_id"] = correlation
        detail = event.get("diagnostic")
        if event["outcome"] == "failure" and diag.valid(detail):
            public["diagnostic"] = detail.copy()
        public_events.append(public)
    return {"quota_total": total, "last_used_at": last, "usage_revision": revision,
            "successful_images_total": _successful_images(m),
            "recent_usage": public_events,
            "cycle_success_ranges": ranges}
