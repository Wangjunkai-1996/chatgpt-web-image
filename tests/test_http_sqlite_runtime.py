"""Verify the guarded SQLite HTTP lifespan runs quota maintenance."""
from threading import Event

from fastapi.testclient import TestClient

from cgimg.http_api import create_app
from cgimg.http_management_api import Settings
from cgimg.http_managed_schema import M
from tests.test_http_api import KEY
from tests.test_http_sqlite_maintenance_process import _python, _SUCCESS_SCRIPT, runner, runtime  # noqa: F401
from tests.test_http_sqlite_permit import stores  # noqa: F401
from tests.test_http_sqlite_usage import scenario  # noqa: F401


def test_sqlite_lifespan_runs_maintenance_with_the_instance_permit(runtime, monkeypatch):
    gate, ledger, row = runtime
    with gate.instance():
        pass
    applied = Event()
    current = runner.run_quota_recheck

    def local_quota_recheck(selected, *, stop_event):
        if current(selected, _python(_SUCCESS_SCRIPT), timeout=4, stop_event=stop_event):
            applied.set()
            return True
        return False

    monkeypatch.setattr(runner, "run_quota_recheck", local_quota_recheck)
    settings = Settings("m" * 32, "source", "target", None)
    with TestClient(create_app(KEY, sqlite_writer=ledger, management=settings)):
        assert applied.wait(5)
    assert ledger.get_account(row["_cgimg_http_id"])[M]["quota_remaining"] == 1
    assert gate.snapshot()["maintenance"] == 0
