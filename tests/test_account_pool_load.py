"""Smoke test the offline benchmark against the current private image routes."""
import json
from pathlib import Path
import subprocess
import sys


def test_short_workload_reaches_both_backends():
    script = Path(__file__).resolve().parents[1] / "scripts" / "account-pool-load.py"
    result = subprocess.run(
        [sys.executable, "-B", str(script), "--profile", "sustained", "--groups", "1",
         "--backend", "both", "--scale", "1"],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    reports = json.loads(result.stdout)["results"]
    assert [report["backend"] for report in reports] == ["json", "sqlite"]
    for report in reports:
        assert report["counts"]["http_200"] == report["counts"]["complete"] == 4
        assert report["counts"]["readiness_http_200"] == 1
        assert report["counts"]["images_returned"] == report["claim_ms"]["count"] == 6
        assert not report["pending_by_evidence"]
