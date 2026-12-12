"""Durable receipts and returned images for the private single-image API."""
from contextlib import closing, contextmanager
import json
import os
import re
import sqlite3
import time
from uuid import uuid4

from cgimg import http_accounts
from cgimg.http_image_output import MAX_IMAGE_BYTES

HEADER = "X-KKai-Image-Attempt-Id"
PROTOCOL = "X-KKai-Image-Attempt-Protocol"
RECOVERY_ENV = "CGIMG_WORKER_IMAGE_ATTEMPT"
_UUID4 = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_MAX_RESULT = ((MAX_IMAGE_BYTES + 2) // 3) * 4 + 32 * 1024
_MAX_BYTES = 2 * 1024 ** 3
_MAX_ROWS = 4096


class Unavailable(RuntimeError):
    """The image attempt could not be recorded or read safely."""


class Conflict(RuntimeError):
    """The attempt is already bound to another image request."""


def valid_id(value):
    return isinstance(value, str) and _UUID4.fullmatch(value) is not None


def _retention():
    value = int(os.environ.get("CGIMG_IMAGE_ATTEMPT_RETENTION_SECS", "86400"))
    if not 1 <= value <= 7 * 86400:
        raise ValueError("Invalid image attempt retention")
    return value


@contextmanager
def _database():
    directory = http_accounts._path().parent / "image-attempts"
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = directory / "receipts.sqlite3"
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(path, timeout=2)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA auto_vacuum=FULL")
            db.execute("PRAGMA secure_delete=ON")
            db.execute("""
                CREATE TABLE IF NOT EXISTS attempt (
                    id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, claim TEXT NOT NULL,
                    expires REAL NOT NULL, active_until REAL NOT NULL, size INTEGER NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('pending', 'unsubmitted', 'failed', 'ready')),
                    data BLOB, locator TEXT, recheck_at REAL NOT NULL DEFAULT 0,
                    CHECK((state = 'ready') = (data IS NOT NULL))
                )
            """)
            yield db
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise Unavailable("Image attempt storage unavailable") from exc


def _validate_image(data):
    if (not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict)
            or not isinstance(encoded := data[0].get("b64_json"), str) or not encoded):
        raise Unavailable("Invalid stored image attempt result")


def _result(state, data):
    if state == "ready":
        images = json.loads(data)
        _validate_image(images)
    else:
        images = []
    return {"state": state, "data": images}


def claim(identifier, fingerprint, request_budget):
    """Return an exclusive claim for a new attempt, or the existing receipt."""
    with _database() as db:
        db.execute("BEGIN IMMEDIATE")
        now = time.time()
        db.execute("DELETE FROM attempt WHERE expires <= ?", (now,))
        row = db.execute("SELECT fingerprint, state, data FROM attempt WHERE id = ?", (identifier,)).fetchone()
        if row:
            if row[0] != fingerprint:
                raise Conflict("Attempt ID already in use")
            return None, _result(*row[1:])
        count, reserved = db.execute("""
            SELECT count(*), coalesce(sum(size + CASE WHEN active_until > ? THEN ? ELSE 0 END), 0)
            FROM attempt
        """, (now, _MAX_RESULT)).fetchone()
        if count >= _MAX_ROWS or reserved + _MAX_RESULT > _MAX_BYTES:
            raise Unavailable("Image attempt storage is full")
        token = uuid4().hex
        # The pending record must outlive its worker, including at short configured retention.
        active_until = now + request_budget
        expires = active_until + _retention()
        db.execute("""
            INSERT INTO attempt (id, fingerprint, claim, expires, active_until, size, state)
            VALUES (?, ?, ?, ?, ?, 0, 'pending')
        """, (identifier, fingerprint, token, expires, active_until))
        return token, None


def finish(identifier, token, state, data=None):
    if state == "ready":
        _validate_image(data)
    encoded = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode() if data is not None else None
    if encoded is not None and len(encoded) > _MAX_RESULT:
        raise Unavailable("Image attempt result exceeds storage limit")
    with _database() as db:
        db.execute("BEGIN IMMEDIATE")
        now = time.time()
        if encoded is not None:
            reserved, = db.execute("""
                SELECT coalesce(sum(size + CASE WHEN active_until > ? THEN ? ELSE 0 END), 0)
                FROM attempt WHERE id != ? AND expires > ?
            """, (now, _MAX_RESULT, identifier, now)).fetchone()
            if reserved + len(encoded) > _MAX_BYTES:
                raise Unavailable("Image attempt storage is full")
        cursor = db.execute("""
            UPDATE attempt SET state = ?, data = ?, size = ?, expires = ?, active_until = 0,
                               locator = CASE WHEN ? = 'pending' THEN locator ELSE NULL END
            WHERE id = ? AND claim = ? AND state = 'pending' AND expires > ?
        """, (state, encoded, len(encoded) if encoded is not None else 0,
              now + _retention(), state, identifier, token, now))
        if cursor.rowcount != 1:
            raise Unavailable("Image attempt claim unavailable")


def lookup(identifier):
    with _database() as db:
        row = db.execute("SELECT state, data FROM attempt WHERE id = ? AND expires > ?",
                         (identifier, time.time())).fetchone()
        return _result(*row) if row else None


def record_locator(identifier, token, locator):
    with _database() as db:
        db.execute("""
            UPDATE attempt SET locator = ?
            WHERE id = ? AND claim = ? AND state = 'pending' AND active_until > ?
        """, (json.dumps(locator, separators=(",", ":")), identifier, token, time.time()))


def claim_recheck(identifier):
    with _database() as db:
        db.execute("BEGIN IMMEDIATE")
        now = time.time()
        row = db.execute("""
            SELECT claim, locator FROM attempt
            WHERE id = ? AND state = 'pending' AND locator IS NOT NULL
                AND expires > ? AND active_until <= ? AND recheck_at <= ?
        """, (identifier, now, now, now)).fetchone()
        if row is None:
            return None
        db.execute("UPDATE attempt SET recheck_at = ? WHERE id = ?", (now + 30, identifier))
        return row[0], json.loads(row[1])


def prune():
    directory = http_accounts._path().parent / "image-attempts"
    if (directory / "receipts.sqlite3").exists():
        with _database() as db:
            db.execute("DELETE FROM attempt WHERE expires <= ?", (time.time(),))
