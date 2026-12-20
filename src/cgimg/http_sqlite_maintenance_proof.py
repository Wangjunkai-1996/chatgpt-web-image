"""Read and encode a bounded SQLite managed account proof."""
from dataclasses import asdict
import json
import logging
from math import isfinite
import sys
import time

from cgimg.http_account_proof import Proof
from cgimg.http_accounts import _unique_object
from cgimg.http_managed_outcome import UpstreamIssue
from cgimg.http_quota_preflight import read_binding_proof
from cgimg.http_release import WriteDenied
from cgimg.http_sqlite_ledger import LedgerIdentity, LedgerUnavailable, SqliteLedger
from cgimg.http_sqlite_maintenance_lease import MaintenanceLease, read_quota_recheck
from cgimg.http_upstream_transport import _retry_after


_QUOTA_READS = {
    ("GET", "https://chatgpt.com/backend-api/me"): ("identity", "web_me"),
    ("GET", "https://chatgpt.com/backend-api/accounts/check/v4-2023-04-27?timezone_offset_min=-480"):
        ("plan", "web_accounts"),
    ("POST", "https://chatgpt.com/backend-api/conversation/init"): ("quota", "web_conversation_init"),
}
_PROOF_ISSUES = {
    "identity_mismatch": ("identity_conflict", "identity", "local_validation"),
    "plan_missing": ("plan_unconfirmed", "plan", "web_accounts"),
    "plan_conflict": ("plan_unconfirmed", "plan", "web_accounts"),
    "paid_plan": ("plan_paid", "plan", "web_accounts"),
    "deactivated_workspace": ("workspace_issue", "plan", "web_accounts"),
    "quota_unknown": ("transient", "quota", "web_conversation_init"),
}
_PROOF_ENDPOINTS = {endpoint: stage for stage, endpoint in _QUOTA_READS.values()}


def _http_issue(endpoint, status):
    if not isinstance(endpoint, str) or endpoint not in _PROOF_ENDPOINTS or type(status) is not int:
        return None
    stage = _PROOF_ENDPOINTS[endpoint]
    if status == 401:
        return UpstreamIssue("auth_invalid", stage, endpoint, "upstream_401", status)
    if status == 403:
        return UpstreamIssue("transient", stage, endpoint, "upstream_403", status)
    if status == 429:
        return UpstreamIssue("rate_limit", stage, endpoint, "upstream_429", status)
    if 500 <= status <= 599:
        return UpstreamIssue("transient", stage, endpoint, "upstream_5xx", status)
    return None


def inspect_quota(access_token, expected_identity, deadline):
    """Read identity, plan and quota using the child's selected credential."""
    import cgimg._vendor_path  # noqa: F401
    from services.openai_backend_api import OpenAIBackendAPI

    logging.getLogger("chatgpt2api").disabled = True
    # The empty constructor bypasses the vendored account provider entirely.
    with OpenAIBackendAPI() as backend:
        authorization = f"Bearer {access_token}"
        backend.session.headers["Authorization"] = authorization
        request = backend.session.request

        def read_only_request(method, url, **kwargs):
            headers = {key.lower(): value for key, value in kwargs.get("headers", {}).items()}
            route = _QUOTA_READS.get((method, url))
            if route is None or headers.get("authorization") != authorization:
                raise LedgerUnavailable("SQLite quota worker requested an invalid endpoint or credential")
            remaining = deadline - time.monotonic()
            if remaining < 0.001:
                raise TimeoutError("SQLite quota worker deadline expired")
            kwargs.update(allow_redirects=False, verify=True, timeout=min(kwargs.get("timeout") or remaining, remaining))
            response = request(method, url, **kwargs)
            if issue := _http_issue(route[1], response.status_code):
                if issue.status in (429, 503):
                    issue.delay = _retry_after(response.headers.get("Retry-After"))
                raise issue
            return response

        backend.session.request = read_only_request
        return read_binding_proof(backend, expected_identity)


def worker_main(inspect=inspect_quota, args=None):
    """Run a quota proof reader for exactly one selected binding."""
    directory, ledger_id, batch, version, permit, account_id, lease_id, deadline = sys.argv[1:] if args is None else args
    ledger = SqliteLedger.open_guarded(directory, LedgerIdentity(ledger_id, batch, int(version)), permit)
    gate = ledger._write_gate
    if not gate.worker_admitted():
        raise WriteDenied("SQLite quota worker was not admitted")
    deadline = float(deadline)
    if not isfinite(deadline) or time.monotonic() >= deadline:
        raise TimeoutError("SQLite quota worker deadline expired")
    with gate.write():
        bound = read_quota_recheck(ledger, MaintenanceLease(account_id, lease_id))
    if bound is None:
        raise LedgerUnavailable("SQLite quota worker lease is no longer current")
    access_token, expected_identity, expires_at = bound
    deadline = min(deadline, time.monotonic() + (expires_at - time.time()))
    if time.monotonic() >= deadline:
        raise TimeoutError("SQLite quota worker deadline expired")
    try:
        proof = inspect(access_token, expected_identity, deadline)
    except UpstreamIssue as issue:
        details = _PROOF_ISSUES.get(issue.code)
        if time.monotonic() >= deadline:
            raise
        if details is not None and details[0] == issue.kind:
            print(json.dumps({"code": issue.code}))
        else:
            http_issue = _http_issue(issue.endpoint, issue.status)
            if http_issue is None or (issue.kind, issue.stage, issue.code) != (
                http_issue.kind, http_issue.stage, http_issue.code
            ):
                raise
            evidence = {"code": http_issue.code, "endpoint": http_issue.endpoint}
            if http_issue.status != 401:
                evidence["status"] = http_issue.status
            if http_issue.status in (429, 503) and issue.delay is not None:
                evidence["retry_after"] = issue.delay
            print(json.dumps(evidence))
        return
    if not isinstance(proof, Proof) or time.monotonic() >= deadline:
        raise ValueError("Invalid SQLite quota worker result")
    print(json.dumps(asdict(proof), ensure_ascii=True, allow_nan=False))


def _read_proof(stdout):
    if len(stdout) > 4096:
        raise ValueError("SQLite quota proof exceeds the response limit")
    result = json.loads(stdout, object_pairs_hook=_unique_object)
    if isinstance(result, dict) and "code" in result:
        code = result["code"]
        if result.keys() == {"code"} and code in _PROOF_ISSUES:
            return UpstreamIssue(*_PROOF_ISSUES[code], code)
        if result.keys() == {"code", "endpoint"} and code == "upstream_401":
            if issue := _http_issue(result["endpoint"], 401):
                return issue
        fields = {"code", "endpoint", "status"}
        if result.keys() in (fields, fields | {"retry_after"}):
            issue = _http_issue(result["endpoint"], result["status"])
            if issue is not None and issue.status != 401 and issue.code == code:
                if "retry_after" in result:
                    delay = result["retry_after"]
                    if issue.status not in (429, 503) or type(delay) is not int or not 60 <= delay <= 86400:
                        raise ValueError("Invalid SQLite quota retry delay")
                    issue.delay = delay
                return issue
    return Proof(**result)
