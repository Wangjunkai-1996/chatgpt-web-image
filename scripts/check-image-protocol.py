"""Audit one contiguous protocol window from stdin. Never infer billing or rollout readiness."""
import json
import math
import sys

EVENT = "image_protocol_stats"
ROUTES = {"v1.models", "v1.generate", "v1.edit", "v1.other", "v2.models", "v2.generate", "v2.edit"}
OUTCOMES = {"2xx", "3xx", "4xx", "404", "5xx", "disconnect", "error", "incomplete"}
MAX_WINDOW = 90  # 60 s heartbeat plus scheduler and log overhead.


def unique_fields(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError
    return row


def validate(row, previous):
    seq, phase = row["sequence"], row["phase"]
    started, start, end = row["started_at"], row["window_start"], row["window_end"]
    if (type(seq) is not int or seq < 1 or phase not in ("start", "interval", "stop")
            or (phase == "start") != (seq == 1) or (phase == "start" and started != start)
            or not all(type(t) in (int, float) and math.isfinite(t) for t in (started, start, end))
            or not 0 <= started <= start <= end or end - start > MAX_WINDOW
            or not isinstance(row["routes"], dict) or row["routes"].keys() != ROUTES):
        raise ValueError
    if previous and (previous["phase"] == "stop" or seq != previous["sequence"] + 1
                     or started != previous["started_at"] or start != previous["window_end"] or end == start):
        raise ValueError

    for label, counts in row["routes"].items():
        entered, finished, active = counts["entered"], counts["finished"], counts["in_flight"]
        outcomes = counts["outcomes"]
        if (not isinstance(outcomes, dict) or not outcomes.keys() <= OUTCOMES
                or any(type(n) is not int or n < 0 for n in (entered, finished, active, *outcomes.values()))
                or finished + active != entered or sum(outcomes.values()) != finished):
            raise ValueError
        if previous:
            old = previous["routes"][label]
            if (entered < old["entered"]
                    or any(outcomes.get(name, 0) < count for name, count in old["outcomes"].items())):
                raise ValueError


def audit(lines):
    first = last = None
    count = 0
    for number, line in enumerate(lines, 1):
        if EVENT not in line:
            continue
        try:
            row = json.loads(line[line.index("{"):], object_pairs_hook=unique_fields)
            if row.get("event") != EVENT:
                continue
            validate(row, last)
        except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
            return 2, {"status": "invalid_window", "line": number}
        first = first or row
        last = row
        count += 1

    report = {"status": "insufficient_samples", "snapshots": count}
    if count < 2:
        return 1, report
    # The first cumulative reading is the baseline. Its earlier traffic is outside the window.
    entered = {key: last["routes"][key]["entered"] - base["entered"] for key, base in first["routes"].items()}
    pending = sum(base["in_flight"] for key, base in first["routes"].items() if key.startswith("v1."))
    v2 = [key for key in entered if key.startswith("v2.")]
    outcomes = dict.fromkeys(sorted(OUTCOMES), 0)
    new_2xx_min = 0
    for key in v2:
        base, current = first["routes"][key], last["routes"][key]
        delta = {name: n - base["outcomes"].get(name, 0) for name, n in current["outcomes"].items()}
        for name, n in delta.items():
            outcomes[name] += n
        # A completion can belong to a request already active on this same route.
        new_2xx_min += max(0, delta.get("2xx", 0) - base["in_flight"])
    report.update(window_start=first["window_end"], window_end=last["window_end"],
                  entered=entered, initial_v1_in_flight=pending, v2_samples=sum(entered[key] for key in v2),
                  initial_v2_in_flight=sum(first["routes"][key]["in_flight"] for key in v2),
                  final_v2_in_flight=sum(last["routes"][key]["in_flight"] for key in v2),
                  v2_outcomes=outcomes, v2_new_2xx_min=new_2xx_min)
    if pending or any(n for key, n in entered.items() if key.startswith("v1.")):
        return 1, {**report, "status": "v1_observed"}
    if not new_2xx_min:
        return 1, report
    return 0, {**report, "status": "window_checked"}


if __name__ == "__main__":
    code, result = audit(sys.stdin)
    print(json.dumps({"scope": "protocol_only", **result}, separators=(",", ":")))
    sys.exit(code)
