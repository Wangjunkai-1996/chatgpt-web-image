"""Aggregate redacted request results from the rotating image event log."""
import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import json
from math import ceil
import os
from pathlib import Path

from cgimg.http_event_log import EVENT_BACKUPS, safe_record

BEIJING = timezone(timedelta(hours=8))


class _Summary:
    def __init__(self):
        self.outcomes = Counter()
        self.status = Counter()
        self.errors = Counter()
        self.times = []
        self.requested = self.returned = 0

    def add(self, row):
        self.outcomes[row["outcome"]] += 1
        self.status[row["http_status"]] += 1
        if code := row.get("error_code"):
            self.errors[code] += 1
        self.times.append(row["duration_ms"])
        self.requested += row.get("requested_images") or 0
        self.returned += row["response_images"]

    def result(self):
        self.times.sort()
        count = len(self.times)
        complete = self.outcomes["complete"]
        return {
            "requests": count, "complete": complete, "partial": self.outcomes["partial"],
            "failed": self.outcomes["failed"], "complete_rate": round(complete / count, 4) if count else None,
            "requested_images": self.requested, "response_images": self.returned,
            "image_rate": round(self.returned / self.requested, 4) if self.requested else None,
            "p95_ms": self.times[ceil(count * .95) - 1] if count else None,
            "p99_ms": self.times[ceil(count * .99) - 1] if count else None,
            "status": dict(self.status), "errors": dict(self.errors),
        }


def _valid(row):
    n, images = row.get("requested_images"), row.get("response_images")
    if n is not None and (type(n) is not int or not 1 <= n <= 4):
        return False
    return (row.get("route") in ("edit", "generate") and type(images) is int and 0 <= images <= (n or 0)
            and type(row.get("duration_ms")) in (float, int) and row["duration_ms"] >= 0
            and type(row.get("http_status")) is int and 100 <= row["http_status"] <= 599
            and row.get("outcome") in ("complete", "partial", "failed"))


def _latency(samples):
    samples.sort()
    n = len(samples)
    return {"count": n, **{f"p{p}_ms": samples[ceil(n * p / 100) - 1] for p in (50, 95, 99)}}


def report(directory, *, end, hours=24):
    start = end - timedelta(hours=hours)
    groups = defaultdict(_Summary)
    totals = _Summary()
    incidents = Counter()
    failures, rejected, reselection = Counter(), Counter(), Counter()
    timings = defaultdict(list)
    stream_attempts, outcomes = [], {}
    skipped = 0
    first = last = None
    with ExitStack() as stack:
        # Keep descriptors open across rollover. Never count the same inode twice.
        files = {}
        for index in range(EVENT_BACKUPS + 1):
            path = Path(directory) / ("events.jsonl" if not index else f"events.jsonl.{index}")
            try:
                stream = stack.enter_context(path.open("rb"))
            except FileNotFoundError:
                continue
            stat = os.fstat(stream.fileno())
            files[stat.st_dev, stat.st_ino] = stream
        if not files:
            raise FileNotFoundError("No image event log")
        for stream in files.values():
            for line in stream:
                try:
                    row = safe_record(json.loads(line))
                    at = datetime.fromisoformat(row["at"])
                    if at.tzinfo is None:
                        raise ValueError
                    first = min(first or at, at)
                    last = max(last or at, at)
                    if not start <= at < end:
                        continue
                    event = row["event"]
                    if event == "image_request_result":
                        if not _valid(row):
                            raise ValueError
                        n = row.get("requested_images")
                        size = "unknown" if not n else "single" if n == 1 else "multi"
                        groups[f'{row["route"]}_{size}'].add(row)
                        totals.add(row)
                    elif event == "image_worker_failure":
                        failures[row.get("attribution") or row.get("code", "unknown")] += 1
                    elif event == "image_admission_rejected":
                        rejected[row.get("reason", "unknown")] += 1
                    elif event == "image_admission_reselection":
                        for key in ("retry_attempts", "retry_successes", "retry_unavailable"):
                            value = row.get(key)
                            if type(value) is int and value >= 0:
                                reselection[key] += value
                        reselection.update(row.get("rejected", {}))
                    elif event == "image_worker_timing":
                        if attempt := row.get("attempt_id"):
                            outcomes[attempt] = row.get("outcome")
                        ms = row.get("timing_ms")
                        if not isinstance(ms, dict):
                            raise ValueError
                        if (row.get("outcome") == "success" and row.get("route") and "worker" in ms
                                and row.get("child_timing_missing") is False):
                            kind = "upscaled" if "upscale" in ms else "native"
                            timings[f'{row["route"]}_{kind}'].append(ms["worker"])
                            for phase in ("upscale", "upscale_wait"):
                                if phase in ms:
                                    timings[phase].append(ms[phase])
                    elif event in ("image_worker_settlement_failed", "image_worker_settlement_recovered",
                                   "image_attempt_recovery_hold"):
                        incidents[event] += 1
                    elif (event == "image_poll_retry" and row.get("stage") == "stream"
                          and row.get("code") == "upstream_timeout"):
                        incidents["stream_timeout_retries"] += 1
                        stream_attempts.append(row.get("attempt_id"))
                except (KeyError, ValueError, TypeError, RecursionError, OverflowError):
                    skipped += 1
    recovery = Counter()
    for attempt in stream_attempts:
        outcome = outcomes.get(attempt)
        if not outcome:
            recovery["unknown"] += 1
        else:
            recovery["success" if outcome == "success" else "failed"] += 1
    known = recovery["success"] + recovery["failed"]
    recovery_rate = round(recovery["success"] / known, 4) if known else None
    return {
        "event": "image_daily_report", "start": start.isoformat(), "end": end.isoformat(),
        "archive": {"files": len(files), "skipped_lines": skipped, "first_at": first and first.isoformat(),
                    "last_at": last and last.isoformat(), "starts_late": first is None or first > start},
        "overall": totals.result(), "groups": {key: group.result() for key, group in groups.items()},
        "incidents": dict(incidents), "worker_failures": dict(failures), "admission_rejections": dict(rejected),
        "reselection": dict(reselection), "stream_recovery": {**recovery, "success_rate": recovery_rate},
        "worker_latency": {key: _latency(samples) for key, samples in timings.items()},
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", default=os.environ.get("CGIMG_IMAGE_EVENT_LOG_DIR"))
    window = parser.add_mutually_exclusive_group()
    window.add_argument("--hours", type=int, default=24)
    window.add_argument("--yesterday", action="store_true", help="Previous Beijing calendar day")
    args = parser.parse_args(argv)
    if not args.directory or args.hours <= 0:
        parser.error("Provide an event directory and positive hours")
    end = datetime.now(BEIJING)
    if args.yesterday:
        end = end.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        result = report(args.directory, end=end, hours=args.hours)
    except (OSError, OverflowError):
        parser.error("Could not read the event archive for this window")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
