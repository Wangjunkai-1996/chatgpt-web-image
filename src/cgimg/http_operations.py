"""Run settlement checks and a daily local report inside the HTTP lifespan."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import json
import logging

from cgimg.http_daily_report import BEIJING, report
from cgimg.http_sqlite_release_control import ledger_activity

_log = logging.getLogger("uvicorn.error")
_INTERVAL = 30


class Operations:
    def __init__(self, ledger, directory):
        self.ledger = ledger
        self.directory = directory
        self.reported = None
        self.alert = None

    def tick(self):
        midnight = datetime.now(BEIJING).replace(hour=0, minute=0, second=0, microsecond=0)
        daily = self.directory and self.reported != midnight
        snapshot = None
        if self.ledger is not None:
            self.ledger.settlements.retry(self.ledger)
            pending, total = self.ledger.settlements.counts()
            try:
                snapshot = ledger_activity(self.ledger, include_balances=bool(daily))
                alert = {"settlement_failures": pending, "evidence_conflicts": snapshot["evidence_conflicts"],
                         "expired_generation_reservations": snapshot["expired_generation_reservations"]}
            except Exception:
                alert = {"ledger_unavailable": True, "settlement_failures": pending}
            if alert != self.alert and (self.alert or any(alert.values())):
                level = logging.ERROR if any(alert.values()) else logging.INFO
                _log.log(level, "%s", json.dumps({"event": "image_settlement_alert", **alert}))
            self.alert = alert
        if daily:
            result = report(self.directory, end=midnight)
            if self.ledger is not None:
                result.update(ledger_now=snapshot, settlement_failures_now=pending,
                              settlement_failures_since_start=total)
            _log.info("%s", json.dumps(result, separators=(",", ":")))
            self.reported = midnight


@asynccontextmanager
async def monitoring(ledger, directory):
    stopped = asyncio.Event()
    operations = Operations(ledger, directory)

    async def run():
        while not stopped.is_set():
            try:
                await asyncio.wait_for(stopped.wait(), timeout=_INTERVAL)
            except TimeoutError:
                try:
                    await asyncio.to_thread(operations.tick)
                except Exception:
                    _log.error("image_operations_check_failed")

    task = asyncio.create_task(run())
    try:
        yield
    finally:
        stopped.set()
        await task
