"""Review the private rotating image error archive without opening an account store."""
import argparse
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import re

from cgimg.http_event_log import ERROR_BACKUPS, safe_record
from cgimg.http_error_case import explain_case, rejected_attempt
from cgimg.http_image_trace import request_id

_OUTCOMES = {"failed": "failed", "partial": "partial", "complete": "recovered"}
_CASE = re.compile("[a-f0-9]{32}")


@dataclass(slots=True)
class _Case:
    last: datetime
    ended: datetime | None = None
    outcome: str = "no_result"
    error: str | None = None
    stage: str | None = None
    stop: str | None = None
    workers: set[str] = field(default_factory=set)
    retry: str | None = None

    def observe(self, at, row):
        self.last = max(self.last, at)
        event = row["event"]
        if event == "image_request_result" and (not self.ended or at >= self.ended):
            self.ended = at
            self.outcome = _OUTCOMES[row["outcome"]]
            self.error = row.get("error_code")
            self.stage = row.get("request_stage")
        elif event == "image_request_admission" and row.get("stop_reason"):
            self.stop = row["stop_reason"]
        elif event == "image_admission_rejected":
            self.stop = self.stop or row.get("reason")
        elif event == "image_worker_failure" and not rejected_attempt(row):
            reason = row.get("attribution") or row.get("code")
            status = row.get("http_status")
            if reason == "upstream_http_error" and type(status) is int and 400 <= status <= 599:
                reason = f"upstream_http_{status}"
            if reason and reason not in ("worker_failed", "unknown", "no_image"):
                self.workers.add(reason)
        elif event == "image_poll_retry":
            self.retry = row.get("code")
        elif event == "image_admission_reselection":
            rejected = row.get("rejected", {})
            self.retry = next(iter(rejected)) if len(rejected) == 1 else "reselection"

    def reason(self):
        if self.stage == "response":
            return "response_failed"
        if self.stage in ("validate", "edit_upload"):
            return self.error or self.stage
        if (self.error in ("image_auth_unavailable", "image_upstream_quota_exhausted")
                and self.stop in ("no_accounts_configured", "no_eligible_accounts", "reselection_exhausted")):
            return self.error
        if self.stop == "content_policy_violation" and self.workers == {"upstream_refusal"}:
            return "upstream_refusal"
        if self.stop and self.stop not in ("worker_failed", "result_poll_timeout", "image_result_missing"):
            return self.stop
        if self.workers:
            return next(iter(self.workers)) if len(self.workers) == 1 else "mixed_worker_errors"
        return self.stop or self.error or (self.retry if self.outcome in ("recovered", "no_result") else None) or "unknown"


def _read(directory, archive):
    first = last = None
    for index in range(ERROR_BACKUPS, -1, -1):
        path = directory / (f"errors.jsonl.{index}" if index else "errors.jsonl")
        try:
            stream = path.open("rb")
        except FileNotFoundError:
            continue
        archive["files"] += 1
        with stream:
            for line in stream:
                try:
                    raw = json.loads(line)
                    row = safe_record(raw) if isinstance(raw, dict) else None
                    if not row or not _CASE.fullmatch(row["case_id"]):
                        raise ValueError
                    at = datetime.fromisoformat(row["at"])
                    if at.tzinfo is None:
                        raise ValueError
                    at = at.astimezone(UTC)
                    row["at"] = at.isoformat()
                    if row["event"] == "image_request_result" and row["outcome"] not in _OUTCOMES:
                        raise ValueError
                except (KeyError, ValueError, TypeError, RecursionError, OverflowError):
                    archive["skipped_lines"] += 1
                    continue
                if first is None or at < first:
                    first = at
                if last is None or at > last:
                    last = at
                yield at, row
    archive.update(first_at=first and first.isoformat(), last_at=last and last.isoformat())


def report(directory, *, hours=24, case_id=None, gateway_id=None, now=None):
    end = now or datetime.now(UTC)
    start = end - timedelta(hours=hours)
    archive = {"files": 0, "skipped_lines": 0}
    cases = {}
    events = []
    matched = set()
    for at, row in _read(Path(directory), archive):
        key = row["case_id"]
        if gateway_id:
            if row.get("sub2api_request_id") == gateway_id:
                matched.add(key)
            continue
        if case_id and key != case_id:
            continue
        if key not in cases:
            cases[key] = _Case(at)
        cases[key].observe(at, row)
        if case_id:
            events.append((datetime.fromisoformat(row["observed_at"]) if "observed_at" in row else at, row))
    if gateway_id:
        return {"archive": archive, "case_ids": sorted(matched)}
    if case_id:
        events.sort(key=lambda pair: pair[0])
        rows = [row for _, row in events]
        diagnosis = explain_case(rows, cases[case_id].reason(), cases[case_id].outcome) if rows else None
        return {"case_id": case_id, "diagnosis": diagnosis, "events": rows, "archive": archive}

    # Keep evidence preceding the window when the request finished inside it.
    totals = dict.fromkeys((*_OUTCOMES.values(), "no_result"), 0)
    reasons = {}
    samples = {}
    for key, case in cases.items():
        at = case.ended or case.last
        if not start <= at <= end:
            continue
        totals[case.outcome] += 1
        reason = case.reason()
        reasons.setdefault(reason, Counter())[case.outcome] += 1
        priority = (case.outcome in ("failed", "partial"), at, key)
        samples[reason] = max(priority, samples.get(reason, priority))
    issues = [{"reason": reason, "count": counts.total(), "outcomes": dict(counts),
               "affected": counts["failed"] + counts["partial"],
               "case_id": samples[reason][2]} for reason, counts in reasons.items()]
    issues.sort(key=lambda item: (-item["affected"], -item["count"], item["reason"]))
    return {"archive": archive, "window": {"start": start.isoformat(), "end": end.isoformat()},
            "totals": totals, "issues": issues}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", default=os.environ.get("CGIMG_IMAGE_EVENT_LOG_DIR"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--hours", type=int, default=24, help="Look back this many hours (default 24)")
    mode.add_argument("--case", dest="case_id", help="Show a local case across all retained files")
    mode.add_argument("--request", help="Find local case IDs by gateway request UUID")
    args = parser.parse_args(argv)
    if not args.directory or not Path(args.directory).is_dir():
        parser.error("Set CGIMG_IMAGE_EVENT_LOG_DIR or pass an existing --directory")
    if args.case_id is not None and not _CASE.fullmatch(args.case_id):
        parser.error("Expected a 32-character lowercase hexadecimal case ID")
    if args.request is not None and not request_id(args.request):
        parser.error("Expected a gateway request UUID")
    if args.hours < 1:
        parser.error("--hours must be positive")
    try:
        result = report(args.directory, hours=args.hours, case_id=args.case_id, gateway_id=request_id(args.request))
    except OverflowError:
        parser.error("--hours exceeds the available date range")
    except OSError:
        parser.error("Could not read the error archive")
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
