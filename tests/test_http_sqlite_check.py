import json
import sqlite3

import pytest

from cgimg import http_sqlite_check


@pytest.mark.parametrize(("version", "ready"), [
    ((3, 40, 1), False), ((3, 51, 2), False), ((3, 51, 3), True),
    ((3, 44, 6), True), ((3, 50, 7), True),
])
def test_reports_runtime_and_checks_wal_without_reusing_any_ledger(tmp_path, monkeypatch, capsys, version, ready):
    library = {"path": "/test/libsqlite3.so", "sha256": "synthetic", "debian_package": None}
    monkeypatch.setattr(http_sqlite_check, "_linked_library", lambda: library)
    monkeypatch.setattr(sqlite3, "sqlite_version_info", version)
    assert http_sqlite_check.main([str(tmp_path)]) == (0 if ready else 1)
    report = json.loads(capsys.readouterr().out)
    assert report["sqlite_version"] == sqlite3.sqlite_version and report["sqlite_source_id"]
    assert report["ready"] == ready and report["linked_library"] == library
    assert report["blockers"] == ([] if ready else ["wal_reset_fix_unverified"])
    assert not list(tmp_path.iterdir())
