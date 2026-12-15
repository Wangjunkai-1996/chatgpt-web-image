"""Run managed account proof checks in an admitted and bounded child process."""
import logging
from math import isfinite
import subprocess
import sys
import time

from cgimg.http_managed_outcome import UpstreamIssue
from cgimg.http_release import ADMITTED_ENV, INSTANCE_FD_ENV, maintenance_claim, worker_options
from cgimg.http_sqlite_ledger import LedgerUnavailable
from cgimg.http_sqlite_maintenance import (
    claim_quota_recheck, complete_quota_recheck, fail_quota_recheck, release_quota_recheck,
)
from cgimg.http_sqlite_maintenance_proof import _read_proof, worker_main
from cgimg.http_worker_cleanup import stop_child


_log = logging.getLogger(__name__)


def _handle_failure(ledger, work, failure, issue=None):
    if issue is not None and issue.status is not None:
        _log.warning("sqlite_quota_worker_failed reason=%s endpoint=%s http_status=%d",
                     failure, issue.endpoint, issue.status)
    else:
        _log.warning("sqlite_quota_worker_failed reason=%s", failure)
    if not fail_quota_recheck(ledger, work, worker_exited=True, issue=issue):
        release_quota_recheck(ledger, work, worker_exited=True)


def _capture_output(process, deadline, stop_event):
    while stop_event is None or not stop_event.is_set():
        remaining = max(0, deadline - time.monotonic())
        try:
            stdout, _ = process.communicate(timeout=min(0.1, remaining) if stop_event is not None else remaining)
            return stdout
        except subprocess.TimeoutExpired:
            if stop_event is None or time.monotonic() >= deadline:
                raise
    return None


def _stop_and_release(ledger, work, process):
    if process is not None and not stop_child(process, force=True):
        raise LedgerUnavailable("SQLite quota worker exit could not be confirmed")
    release_quota_recheck(ledger, work, worker_exited=True)
    return False


def run_quota_recheck(ledger, worker_command=None, *, timeout=210, stop_event=None):
    """Run one isolated maintenance turn with the quota proof worker."""
    if worker_command is None:
        worker_command = (sys.executable, "-m", "cgimg.http_sqlite_maintenance_process")
    if not worker_command or type(timeout) not in (int, float) or not isfinite(timeout) or timeout <= 0:
        raise ValueError("Invalid SQLite quota worker configuration")
    gate = ledger._write_gate
    if gate is None:
        raise LedgerUnavailable("SQLite quota worker requires the release permit")
    if stop_event is not None and stop_event.is_set():
        return False
    with gate.enter("maintenance") as accepted:
        if not accepted:
            return False
        options = worker_options({})
        if not {ADMITTED_ENV, INSTANCE_FD_ENV} <= options["env"].keys():
            raise LedgerUnavailable("SQLite quota worker requires an active release instance")
        with maintenance_claim():
            work = claim_quota_recheck(ledger, duration=timeout + 10)
        if work is None:
            return False
        if stop_event is not None and stop_event.is_set():
            return _stop_and_release(ledger, work, None)
        deadline = time.monotonic() + timeout
        identity = ledger.identity
        args = [*worker_command, str(ledger.path.parent), identity.ledger_id, identity.batch_id,
                str(identity.version), str(gate.path), work.account_id, work.lease_id, str(deadline)]
        try:
            process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, **options)
        except (OSError, ValueError):
            if stop_event is not None and stop_event.is_set():
                return _stop_and_release(ledger, work, None)
            _handle_failure(ledger, work, "worker_start_failed")
            return False
        try:
            stdout = _capture_output(process, deadline, stop_event)
        except (subprocess.TimeoutExpired, OSError) as exc:
            if not stop_child(process, force=True):
                # The child still owns its identity reservation.
                raise LedgerUnavailable("SQLite quota worker exit could not be confirmed") from None
            if stop_event is not None and stop_event.is_set():
                return _stop_and_release(ledger, work, None)
            _handle_failure(ledger, work, "worker_timeout" if isinstance(exc, subprocess.TimeoutExpired)
                            else "worker_io_failed")
            return False
        if stdout is None or (stop_event is not None and stop_event.is_set()):
            return _stop_and_release(ledger, work, process)
        if time.monotonic() >= deadline:
            _handle_failure(ledger, work, "worker_timeout")
            return False
        if process.returncode:
            _handle_failure(ledger, work, "worker_failed")
            return False
        try:
            proof = _read_proof(stdout)
            if isinstance(proof, UpstreamIssue):
                _handle_failure(ledger, work, proof.code, proof)
                return False
            if complete_quota_recheck(ledger, work, proof, worker_exited=True):
                return True
        except (KeyError, ValueError, TypeError, RecursionError):
            _handle_failure(ledger, work, "worker_protocol_error")
            return False
        release_quota_recheck(ledger, work, worker_exited=True)
        return False


if __name__ == "__main__":
    try:
        worker_main()
    except Exception:
        # Parent logs and backs off with a redacted failure class on nonzero exit.
        raise SystemExit(1) from None
