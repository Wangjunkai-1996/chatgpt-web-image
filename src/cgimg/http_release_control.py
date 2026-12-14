"""Local operator interface for a single HTTP process and its JSON ledger."""
import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import os
import socket
import time

from cgimg import http_accounts, http_leases
from cgimg.auth.store import _auth_path
from cgimg.http_account_lock_timing import pool_timing_snapshot
from cgimg.http_release import configured_gate
from cgimg.http_worker_cleanup import worker_activity

_ACTIONS = ("status", "timings", "drain", "freeze", "resume")


def service_gate():
    gate = configured_gate(http_accounts._path())
    if gate and (gate.ledger == _auth_path().resolve()
                 or gate.ledger.parent == gate.path.parent):
        raise RuntimeError("HTTP release control requires separate state and HTTP account directories")
    return gate


def _ledger_activity():
    counts = {"active_leases": 0, "expired_leases": 0, "unsettled_usage": 0,
              "uncertain_balances": 0}
    now = time.time()
    # Replacement is atomic. The drain check cannot use a read that upgrades legacy JSON.
    rows = http_accounts._read_all(migrate=False, missing_ok=False)
    oldest_expired = 0
    for row in rows:
        lease = row.get(http_leases.LEASE_FIELD)
        if http_leases.LEASE_FIELD in row:
            field = "active_leases" if http_leases._active(row, now) else "expired_leases"
            counts[field] += 1
            if field == "expired_leases":
                oldest_expired = max(oldest_expired, int(now - lease["expires"]))
        counts["unsettled_usage"] += isinstance(lease, dict) and lease.get("usage_pending") is True
        counts["uncertain_balances"] += bool(row.get(http_accounts.MANAGED_FIELD, {}).get("usage_balance_uncertain"))
    return {**counts, "oldest_expired_lease_seconds": oldest_expired}


class ReleaseControl:
    def __init__(self, gate, dispatcher):
        self.gate = gate
        self.dispatcher = dispatcher
        self.socket_path = gate.path.with_name(gate.path.name + ".sock")
        self.drain_revision = None

    def _status(self):
        state = self.gate.snapshot()
        activity = {**self.dispatcher.activity(), **worker_activity()}
        try:
            ledger = _ledger_activity()
        except (OSError, OverflowError, http_accounts.StoreUnavailable):
            ledger = None
        verified_drain = (state["mode"] == "draining" and state["revision"] == self.drain_revision)
        ready = (verified_drain and not (state["requests"] or state["maintenance"] or any(activity.values()))
                 and ledger is not None and not any(ledger.values()))
        return {**state, **activity, "ledger": ledger, "can_freeze": ready,
                "drain_started_by_this_process": verified_drain}

    def execute(self, words):
        match words:
            case ["status"]:
                return self._status()
            case ["timings"]:
                return pool_timing_snapshot()
            case ["drain"]:
                current = self.gate.snapshot()
                if current["mode"] == "running":
                    self.drain_revision = self.gate.transition("draining", revision=current["revision"])
                elif current["mode"] != "draining" or current["revision"] != self.drain_revision:
                    raise ValueError("Resume after reviewing shutdown evidence, then start a new drain")
                return self._status()
            case ["freeze", revision]:
                status = self._status()
                if status["revision"] != revision or not status["can_freeze"]:
                    raise ValueError("Current drain has not passed the freeze checks")
                self.gate.transition("frozen", revision=revision)
                return self._status()
            case ["resume"]:
                if self._status()["ledger"] is None:
                    raise ValueError("The HTTP account ledger is unavailable")
                self.gate.transition("running")
                self.drain_revision = None
                return self._status()
            case _:
                raise ValueError("Invalid release command")

    @asynccontextmanager
    async def serve(self):
        commands = asyncio.Lock()

        async def handle(reader, writer):
            try:
                async with asyncio.timeout(5):
                    words = (await reader.readline()).decode("ascii").split()
                async with commands:
                    response = await asyncio.to_thread(self.execute, words)
            except ValueError as exc:
                response = {"error": str(exc) if type(exc) is ValueError else "Invalid release command"}
            except (TimeoutError, OSError):
                response = {"error": "Release control unavailable"}
            try:
                writer.write(json.dumps(response, separators=(",", ":")).encode("ascii") + b"\n")
                await writer.drain()
            except OSError:
                pass
            finally:
                writer.close()

        with self.gate.instance():
            self.socket_path.unlink(missing_ok=True)
            server = await asyncio.start_unix_server(handle, path=self.socket_path, limit=512)
            try:
                os.chmod(self.socket_path, 0o600)
                async with server:
                    yield
            finally:
                self.socket_path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("initialize", *_ACTIONS))
    parser.add_argument("revision", nargs="?")
    args = parser.parse_args()
    if (args.command == "freeze") != bool(args.revision):
        parser.error("freeze requires the revision from status")
    try:
        gate = service_gate()
        if not gate:
            raise ValueError("Set CGIMG_HTTP_RELEASE_STATE and CGIMG_HTTP_ACCOUNT_DIR")
        if args.command == "initialize":
            with gate.instance():
                http_accounts._read_all(migrate=False, missing_ok=False)
                gate.transition("running", initialize=True)
                result = gate.snapshot()
        else:
            address = gate.path.with_name(gate.path.name + ".sock")
            with socket.socket(socket.AF_UNIX) as connection:
                connection.settimeout(10)
                connection.connect(str(address))
                connection.sendall((" ".join(filter(None, (args.command, args.revision))) + "\n").encode("ascii"))
                with connection.makefile("r", encoding="ascii") as stream:
                    result = json.load(stream)
    except (OSError, ValueError, RuntimeError):
        parser.exit(1, "HTTP release command failed. Check the state directory, ledger and running instance.\n")
    print(json.dumps(result, ensure_ascii=True))
    return int("error" in result)


if __name__ == "__main__":
    raise SystemExit(main())
