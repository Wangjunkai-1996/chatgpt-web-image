"""Exercise the offline checker using the live snapshot schema and synthetic counts."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from cgimg.http_protocol_stats import ProtocolStats


def snapshot(seq, requests=0):
    row = ProtocolStats().snapshot()
    row.update(started_at=1, window_start=60 * seq, window_end=60 * (seq + 1),
               phase="interval", sequence=seq)
    if requests:
        row["routes"]["v2.generate"].update(entered=requests, finished=requests, outcomes={"2xx": requests})
    return row


def check(*lines, exit_code):
    script = Path(__file__).parents[1] / "scripts" / "check-image-protocol.py"
    payload = "\n".join(line if isinstance(line, str) else "2026-01-02T03:04:05Z INFO: " + json.dumps(line)
                        for line in lines)
    result = subprocess.run([sys.executable, "-B", str(script)], input=payload, text=True,
                            capture_output=True, timeout=3)
    assert result.returncode == exit_code and not result.stderr
    assert "private" not in result.stdout
    return json.loads(result.stdout)


def test_window_counts_only_deltas_despite_prefixes_and_unrelated_events():
    first, last = snapshot(5, 4), snapshot(6, 6)
    for row in (first, last):
        row["routes"]["v1.edit"].update(entered=3, finished=3, outcomes={"4xx": 3})
    report = check("private", first, {"event": "private", "message": "image_protocol_stats"}, last, exit_code=0)
    assert report["status"] == "window_checked" and report["scope"] == "protocol_only"
    assert report["entered"]["v2.generate"] == 2 and report["entered"]["v1.edit"] == 0
    assert (report["window_start"], report["window_end"]) == (360, 420)


@pytest.mark.parametrize("lines", [(), (snapshot(2),), (snapshot(2, 1), snapshot(3, 1))])
def test_insufficient_without_window_or_new_v2_requests(lines):
    assert check(*lines, exit_code=1)["status"] == "insufficient_samples"


@pytest.mark.parametrize("outcome", ["404", "4xx", "disconnect", "incomplete", None])
def test_v2_attempt_without_success_is_not_evidence(outcome):
    first, last = snapshot(4, 1), snapshot(5, 1)
    last["routes"]["v2.edit"].update(entered=1, finished=int(bool(outcome)), in_flight=int(not outcome),
                                     outcomes={outcome: 1} if outcome else {})
    report = check(first, last, exit_code=1)
    assert report["status"] == "insufficient_samples" and report["v2_samples"] == 1
    assert report["v2_new_2xx_min"] == 0
    assert report["final_v2_in_flight"] == int(not outcome)
    if outcome:
        assert report["v2_outcomes"][outcome] == 1


def test_v2_completion_may_belong_to_request_before_the_window():
    first, last = snapshot(4), snapshot(5, 1)
    first["routes"]["v2.generate"].update(entered=1, in_flight=1)
    last["routes"]["v2.generate"].update(entered=2, in_flight=1)
    report = check(first, last, exit_code=1)
    assert report["v2_outcomes"]["2xx"] == report["initial_v2_in_flight"] == 1
    assert report["v2_new_2xx_min"] == 0
    # A carried generation cannot explain a model query completed in this window.
    last["routes"]["v2.models"].update(entered=1, finished=1, outcomes={"2xx": 1})
    assert check(first, last, exit_code=0)["v2_new_2xx_min"] == 1


@pytest.mark.parametrize("in_flight", [False, True])
@pytest.mark.parametrize("v2_requests", [0, 1])
def test_old_route_entries_and_initial_in_flight_are_visible(in_flight, v2_requests):
    first, last = snapshot(3), snapshot(4, v2_requests)
    if in_flight:
        first["routes"]["v1.other"].update(entered=1, in_flight=1)
    last["routes"]["v1.other"].update(entered=1, finished=1, outcomes={"404": 1})
    assert check(first, last, exit_code=1)["status"] == "v1_observed"


@pytest.mark.parametrize("changes", [
    {"sequence": 8}, {"started_at": 2}, {"window_start": 301}, {"window_end": 399},
    {"phase": "start"}, {"phase": "private"}, {"routes": {}}, {"sequence": 5.0},
])
def test_reject_gap_restart_and_invalid_schema(changes):
    assert check(snapshot(4), {**snapshot(5, 2), **changes}, exit_code=2)["status"] == "invalid_window"


@pytest.mark.parametrize("changes", [
    {"entered": 1}, {"in_flight": True}, {"outcomes": {"2xx": 1}}, {"outcomes": {"404": 2}},
    {"outcomes": {"private": 2}}, {"outcomes": {"2xx": 3, "4xx": -1}},
])
def test_reject_inconsistent_or_decreasing_counters(changes):
    last = snapshot(5, 2)
    last["routes"]["v2.generate"].update(changes)
    assert check(snapshot(4, 1), last, exit_code=2)["status"] == "invalid_window"


def test_reject_truncated_target_event_without_echoing_log():
    assert check(snapshot(2), 'INFO: {"event":"image_protocol_stats","private":',
                 snapshot(3, 1), exit_code=2)["status"] == "invalid_window"
