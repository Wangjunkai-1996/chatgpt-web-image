"""Replay synthetic single-image edits against the JSON pool and a SQLite prototype."""
import argparse
from collections import Counter
from contextlib import closing, contextmanager
from functools import partial
import json
import multiprocessing as mp
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch
from uuid import uuid4

from cgimg import http_accounts as store, http_dispatch as dispatch
from cgimg import http_managed as managed, http_upstream as upstream
from cgimg.http_api import create_app
from fastapi.testclient import TestClient
from tests.test_http_edits import KEY, post


def open_database(path):
    db = sqlite3.connect(path, timeout=0.5, isolation_level=None)
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA synchronous=FULL")
    return db


def init_database(path, rows):
    with closing(open_database(path)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        db.executescript("""
            CREATE TABLE accounts (id TEXT PRIMARY KEY NOT NULL, payload TEXT NOT NULL);
            CREATE TABLE aliases (id TEXT NOT NULL REFERENCES accounts, alias TEXT NOT NULL, PRIMARY KEY(id, alias));
            CREATE TABLE leases (id TEXT PRIMARY KEY NOT NULL REFERENCES accounts, token TEXT NOT NULL);
            CREATE TABLE held (alias TEXT PRIMARY KEY NOT NULL, id TEXT NOT NULL REFERENCES leases ON DELETE CASCADE);
            CREATE INDEX held_lease ON held(id);
        """)
        db.executemany("INSERT INTO accounts VALUES (?, ?)",
                       [(row[store.ID_FIELD], json.dumps(row)) for row in rows])
        db.executemany("INSERT INTO aliases VALUES (?, ?)", [
            (row[store.ID_FIELD], alias) for row in rows for alias in managed._binding_aliases(row)
        ])


def sqlite_snapshot(path, *, blocking):
    with closing(open_database(path)) as db:
        candidates = [json.loads(row[0]) for row in db.execute("""
            SELECT payload FROM accounts WHERE NOT EXISTS (
                SELECT 1 FROM aliases JOIN held USING (alias) WHERE aliases.id = accounts.id
            ) ORDER BY id
        """)]
        configured = db.execute("SELECT count(*) FROM accounts").fetchone()[0]
    return store.DispatchPool(candidates, candidates, configured, Counter(), 0)


def sqlite_claim(path, account_id, ready=None):
    token = uuid4().hex
    with closing(open_database(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if ready is not None:
            ready.send(time.monotonic())
        db.execute("INSERT INTO leases VALUES (?, ?)", (account_id, token))
        db.execute("INSERT INTO held SELECT alias, id FROM aliases WHERE id = ?", (account_id,))
    return token


def sqlite_release(path, account_id, token):
    with closing(open_database(path)) as db:
        db.execute("DELETE FROM leases WHERE id = ? AND token = ?", (account_id, token))


def seed(count):
    for index in range(count):
        email = f"synthetic-{index}@example.test"
        body = {"expected_target_instance": "image", "operation_id": str(uuid4()), "managed_revision": 1,
                "desired_state": "active", "reason": "enroll", "permanent": False,
                "credentials": {"expected_email": email, "access_token": f"access-{index}",
                                "refresh_token": f"refresh-{index}"}}
        managed.receive("synthetic-auth", index + 1, body, b"s" * 32)
        work = managed.claim_maintenance()
        managed.complete_validation(work, upstream.Proof(
            f"synthetic-{index}", email, "personal", 5, managed.timestamp(time.time() + 1800), 5))
    return store._read_all()


def background_claim(path, account_id, hold_ms, ready):
    if path:
        sqlite_release(path, account_id, sqlite_claim(path, account_id, ready))
        return
    lock = store._locked

    @contextmanager
    def hold_after_claim(**kwargs):
        with lock(**kwargs) as wait_ms:
            acquired = time.monotonic()
            ready.send(acquired)
            yield wait_ms
            if hold_ms:
                time.sleep(max(0, acquired + hold_ms / 1000 - time.monotonic()))

    with patch.object(store, "_locked", hold_after_claim):
        work = managed.claim_generation(account_id, 30)
    managed.release(work)


def edit_with_background(client, ctx, path, account_id, hold_ms, arrival_ms):
    receiver, sender = ctx.Pipe(duplex=False)
    child = ctx.Process(target=background_claim, args=(path, account_id, hold_ms, sender))
    child.start()
    try:
        sender.close()
        with receiver:
            assert receiver.poll(5), "background process did not arrive"
            started = receiver.recv()
            time.sleep(max(0, started + arrival_ms / 1000 - time.monotonic()))
            return post(client)
    finally:
        child.join(5)
        if child.is_alive():
            child.kill()
            child.join()
        assert child.exitcode == 0


def replay(ctx, path, account_id, budget, timings):
    receipt = {}

    def run(identifier, _):
        start = time.perf_counter_ns()
        lease = sqlite_claim(path, identifier) if path else managed.claim_generation(identifier, 30)
        receipt["claim_ms"] = round((time.perf_counter_ns() - start) / 1e6, 3)
        if path:
            sqlite_release(path, identifier, lease)
        else:
            managed.release(lease)
        return [{"b64_json": "c3ludGhldGlj"}]

    results = []
    with (patch.object(dispatch, "_LOCK_WAIT_SECS", budget),
          patch.object(dispatch, "load_dispatch_pool", partial(sqlite_snapshot, path) if path else store.load_dispatch_pool),
          patch.object(dispatch, "log_admission", lambda row, *_args, **_kwargs: receipt.update(row)),
          patch("cgimg.http_api.Dispatcher", partial(dispatch.Dispatcher, run_image=run)),
          TestClient(create_app(KEY, max_concurrency=4, batch_concurrency=1)) as client):
        for hold_ms, arrival_ms in timings:
            receipt.clear()
            response = edit_with_background(client, ctx, path, account_id, hold_ms, arrival_ms)
            results.append({"status": response.status_code, "images": len(response.json().get("data", [])),
                            "lock_wait_ms": receipt.get("pool_lock_wait_ms"),
                            "claim_ms": receipt.get("claim_ms"), "reason": receipt.get("stop_reason")})
    return results


def race_claim(path, account_id, start):
    start.wait(timeout=5)
    try:
        sqlite_claim(path, account_id)
    except sqlite3.IntegrityError as exc:
        assert exc.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY
        return False
    return True


def verify_alias_race(ctx, path, account_ids):
    with closing(open_database(path)) as db:
        db.executemany("INSERT INTO aliases VALUES (?, 'synthetic-shared')", [(i,) for i in account_ids[:2]])
    with ctx.Manager() as manager, ctx.Pool(2) as workers:
        start = manager.Barrier(2)
        results = workers.starmap(race_claim, [(path, account_id, start) for account_id in account_ids[:2]])
    assert sorted(results) == [False, True]
    with closing(open_database(path)) as db:
        assert db.execute("SELECT count(*) FROM leases").fetchone() == (1,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    independent = account_ids[2]
    sqlite_release(path, independent, sqlite_claim(path, independent))


def compare(count):
    ctx = mp.get_context("spawn")
    timings = [(190, 0), (205, 5), (220, 10), (235, 15), (250, 20)]
    with TemporaryDirectory(prefix="cgimg-pool-prototype-") as temp, patch.dict(
            os.environ, {"CGIMG_HTTP_ACCOUNT_DIR": temp, "CGIMG_IMAGE_EVENT_LOG_DIR": temp}):
        os.environ.pop("CGIMG_HTTP_RELEASE_STATE", None)
        rows = seed(count)
        account_ids = [row[store.ID_FIELD] for row in rows]
        path = Path(temp) / "prototype.sqlite"
        init_database(path, rows)
        groups = {
            "json_100ms": replay(ctx, None, account_ids[0], 0.1, timings),
            "json_500ms": replay(ctx, None, account_ids[0], 0.5, timings),
            "json_unpadded": replay(ctx, None, account_ids[0], 0.5, [(0, at) for _, at in timings]),
            "sqlite_unpadded": replay(ctx, path, account_ids[0], 0.5, [(0, at) for _, at in timings]),
        }
        assert all(row["status"] == 429 and row["reason"] == "pool_lock_busy" for row in groups["json_100ms"])
        assert all(row["status"] == 200 and row["images"] == 1
                   for name, rows in groups.items() if name != "json_100ms" for row in rows)
        verify_alias_race(ctx, path, account_ids)
        return {"sqlite": sqlite3.sqlite_version, "timing_ms": timings, "aliases_exclusive": True,
                "accounts": count, "results": groups}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--accounts", type=int, default=12, choices=(12, 64))
    print(json.dumps(compare(parser.parse_args().accounts), indent=2))
