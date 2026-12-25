"""Local operator interface for a single HTTP process and ledger."""
import argparse
import asyncio
from contextlib import asynccontextmanager, nullcontext
import json
import os
import socket
import time

from cgimg import http_accounts, http_leases
from cgimg.auth.store import _auth_path
from cgimg.http_account_backend import JSON, configured_backend
from cgimg.http_account_lock_timing import pool_timing_snapshot
from cgimg.http_release import STATE_ENV, configured_gate
from cgimg.http_sqlite_ledger import LedgerIdentity, LedgerUnavailable, SqliteLedger
from cgimg.http_sqlite_release_control import ledger_activity, socket_scope, start_drain
from cgimg.http_worker_cleanup import worker_activity

_ACTIONS = ("status", "timings", "drain", "freeze", "resume")


def service_gate():
    if configured_backend() != JSON:
        raise RuntimeError("HTTP release control requires the JSON account backend")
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
    def __init__(self, gate, dispatcher, *, sqlite_ledger=None):
        if (gate._target is not None and sqlite_ledger is None
                or sqlite_ledger is not None and sqlite_ledger._write_gate is not gate):
            raise ValueError("Release control requires the ledger's own guarded permit")
        self.gate = gate
        self.dispatcher = dispatcher
        self.sqlite_ledger = sqlite_ledger
        self.scope = socket_scope(gate)
        self.socket_path = gate.path.with_name(gate.path.name + ".sock")
        self.drain_revision = None

    def _status(self):
        state = self.gate.snapshot()
        activity = {**self.dispatcher.activity(), **worker_activity()}
        if self.sqlite_ledger is not None:
            pending, total = self.sqlite_ledger.settlements.counts()
            total += activity["settlement_failures"]
            activity["settlement_failures"] += pending
        try:
            ledger = _ledger_activity() if self.sqlite_ledger is None else ledger_activity(self.sqlite_ledger)
        except (OSError, OverflowError, http_accounts.StoreUnavailable, LedgerUnavailable):
            ledger = None
        verified_drain = (state["mode"] == "draining" and state["revision"] == self.drain_revision)
        idle = (verified_drain and not (state["requests"] or state["maintenance"] or any(activity.values()))
                and ledger is not None)
        report = {**state, **activity, "ledger": ledger, "drain_started_by_this_process": verified_drain}
        if self.sqlite_ledger is not None:
            report.update(can_freeze=False, settlement_failures_total=total,
                          drain_complete=idle and not (ledger["maintenance_reservations"]
                                                       or ledger["unclassified_reservations"]))
        else:
            report["can_freeze"] = idle and not any(ledger.values())
        return report

    def execute(self, words):
        if self.sqlite_ledger is not None and words[:1] in (["freeze"], ["resume"]):
            raise ValueError("Use the offline SQLite permit command after stopping the instance")
        match words:
            case ["status"]:
                return self._status()
            case ["timings"]:
                return pool_timing_snapshot()
            case ["drain"]:
                current = self.gate.snapshot()
                if current["mode"] == "running":
                    if self.sqlite_ledger is None:
                        self.drain_revision = self.gate.transition("draining", revision=current["revision"])
                    else:
                        self.drain_revision = start_drain(self.sqlite_ledger, revision=current["revision"])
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
                if self.scope and words[:len(self.scope)] != self.scope:
                    raise ValueError("Release command ledger does not match the running instance")
                async with commands:
                    response = await asyncio.to_thread(self.execute, words[len(self.scope):])
            except ValueError as exc:
                response = {"error": str(exc) if type(exc) is ValueError else "Invalid release command"}
            except (TimeoutError, OSError, LedgerUnavailable):
                response = {"error": "Release control unavailable"}
            try:
                writer.write(json.dumps(response, separators=(",", ":")).encode("ascii") + b"\n")
                await writer.drain()
            except OSError:
                pass
            finally:
                writer.close()

        # SQLite recovery already owns the same instance lock throughout the HTTP lifespan.
        with self.gate.instance() if self.sqlite_ledger is None else nullcontext():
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
    parser.add_argument("--sqlite-dir", help="Guarded SQLite ledger directory of the running instance")
    parser.add_argument("--ledger-id")
    parser.add_argument("--batch")
    parser.add_argument("--schema-version", type=int)
    args = parser.parse_args()
    if (args.command == "freeze") != bool(args.revision):
        parser.error("freeze requires the revision from status")
    try:
        sqlite_target = (args.sqlite_dir, args.ledger_id, args.batch, args.schema_version)
        if any(part is not None for part in sqlite_target):
            if args.command == "initialize" or not all(sqlite_target) or not os.environ.get(STATE_ENV):
                raise ValueError("An explicit SQLite target and release state are required")
            directory, ledger_id, batch, version = sqlite_target
            gate = SqliteLedger.open_guarded(directory, LedgerIdentity(ledger_id, batch, version),
                                             os.environ[STATE_ENV])._write_gate
        else:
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
                words = [*socket_scope(gate), *filter(None, (args.command, args.revision))]
                connection.sendall((" ".join(words) + "\n").encode("ascii"))
                with connection.makefile("r", encoding="ascii") as stream:
                    result = json.load(stream)
    except (OSError, ValueError, RuntimeError):
        parser.exit(1, "HTTP release command failed. Check the state directory, ledger and running instance.\n")
    print(json.dumps(result, ensure_ascii=True))
    return int("error" in result)


if __name__ == "__main__":
    raise SystemExit(main())
