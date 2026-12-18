"""Schema for the isolated account ledger."""

from cgimg.http_inventory_sqlite import SCHEMA as INVENTORY_SCHEMA

SCHEMA_VERSION = 12
HISTORICAL_HOLD_UPDATE_GUARD = """
CREATE TRIGGER IF NOT EXISTS retain_unreconciled_historical_hold
BEFORE UPDATE OF historical_seq ON reservations
WHEN OLD.historical_seq IS NOT NULL AND NEW.historical_seq IS NOT OLD.historical_seq
 AND (NEW.historical_seq IS NOT NULL OR NOT EXISTS (
    SELECT 1 FROM accounts WHERE id = OLD.account_id
      AND json_extract(payload, '$._cgimg_historical_quota_reconciliation.seq') = OLD.historical_seq
      AND json_extract(payload, '$._cgimg_historical_quota_reconciliation.lease_id') = OLD.lease_id
 ))
BEGIN
    SELECT RAISE(ABORT, 'historical usage hold requires a reconciliation receipt');
END;
"""
DISPATCH_CANDIDATE = """(source_instance IS NULL OR (
    json_extract(payload, '$._cgimg_managed.state') = 'ready'
    AND json_extract(payload, '$._cgimg_managed.desired_state') = 'active'
))"""
UNKNOWN_CLOSE_COLUMN = """closed_unknown_at REAL CHECK (closed_unknown_at IS NULL OR (
    managed = 1 AND submit_intent_at IS NOT NULL AND closed_unknown_at >= submit_intent_at
    AND outcome IS NULL AND deferred_command IS NULL
))"""
OPEN_ATTEMPT_TRIGGER = """CREATE TRIGGER retain_open_attempt BEFORE DELETE ON reservations
WHEN EXISTS (SELECT 1 FROM generation_attempts WHERE id = OLD.attempt_id
             AND outcome IS NULL AND closed_unknown_at IS NULL)
BEGIN
    SELECT RAISE(ABORT, 'generation attempt has no verified outcome or exit record');
END"""
SCHEMA = f"""
CREATE TABLE ledger (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    ledger_id TEXT NOT NULL,
    batch_id TEXT NOT NULL
);
CREATE TABLE accounts (
    ordinal INTEGER PRIMARY KEY,
    payload TEXT NOT NULL CHECK (json_valid(payload)),
    id TEXT AS (json_extract(payload, '$._cgimg_http_id')) NOT NULL UNIQUE,
    source_instance TEXT AS (json_extract(payload, '$._cgimg_managed.source_instance')),
    source_account_id INTEGER AS (json_extract(payload, '$._cgimg_managed.account_id')),
    UNIQUE (source_instance, source_account_id)
);
CREATE INDEX dispatch_candidate_ordinal ON accounts(ordinal) WHERE {DISPATCH_CANDIDATE};
CREATE TABLE aliases (
    account_id TEXT NOT NULL REFERENCES accounts(id),
    alias TEXT NOT NULL,
    PRIMARY KEY (account_id, alias)
);
CREATE INDEX aliases_by_identity ON aliases(alias, account_id);
CREATE TABLE generation_attempts (
    id TEXT PRIMARY KEY NOT NULL,
    account_id TEXT NOT NULL REFERENCES accounts(id),
    lease_id TEXT NOT NULL UNIQUE,
    claimed_at REAL NOT NULL,
    expires_at REAL NOT NULL CHECK (expires_at > claimed_at),
    account_digest TEXT NOT NULL,
    managed INTEGER NOT NULL CHECK (managed IN (0, 1)),
    refresh_intent_at REAL CHECK (refresh_intent_at >= claimed_at AND refresh_intent_at < expires_at),
    refresh_completed_at REAL CHECK (refresh_completed_at IS NULL OR
        (refresh_intent_at IS NOT NULL AND refresh_completed_at >= refresh_intent_at
        AND refresh_completed_at < expires_at)),
    preflight_completed_at REAL CHECK (managed = 1 AND preflight_completed_at >= claimed_at
        AND preflight_completed_at < expires_at OR preflight_completed_at IS NULL),
    submit_intent_at REAL CHECK (submit_intent_at >= claimed_at AND submit_intent_at < expires_at),
    submission_blocked INTEGER NOT NULL DEFAULT 0 CHECK (submission_blocked IN (0, 1)),
    deferred_command TEXT CHECK (deferred_command IS NULL OR json_valid(deferred_command)),
    deferred_command_digest TEXT,
    outcome TEXT CHECK (outcome IN ('not_sent', 'rejected', 'used')),
    delivered INTEGER CHECK (delivered IN (0, 1) AND (delivered = 0 OR outcome = 'used')),
    failure_code TEXT CHECK (failure_code IS NULL OR (outcome IS 'used' AND delivered IS 0)),
    finished_at REAL CHECK (finished_at >= COALESCE(submit_intent_at, refresh_completed_at, claimed_at)),
    {UNKNOWN_CLOSE_COLUMN},
    CHECK ((outcome IS NULL AND delivered IS NULL AND finished_at IS NULL)
        OR (outcome IS NOT NULL AND delivered IS NOT NULL AND finished_at IS NOT NULL)),
    CHECK ((outcome IS NULL OR outcome = 'not_sent') OR submit_intent_at IS NOT NULL),
    CHECK (outcome IS NULL OR outcome != 'not_sent' OR submit_intent_at IS NULL),
    CHECK ((deferred_command IS NULL AND deferred_command_digest IS NULL)
        OR (deferred_command IS NOT NULL AND deferred_command_digest IS NOT NULL
            AND managed = 1 AND submission_blocked = 1 AND outcome IS NULL)),
    CHECK (refresh_intent_at IS NULL OR
        ((preflight_completed_at IS NULL AND submit_intent_at IS NULL AND outcome IS NULL)
        OR (refresh_completed_at IS NOT NULL
        AND (preflight_completed_at IS NULL OR preflight_completed_at >= refresh_completed_at)
        AND (submit_intent_at IS NULL OR submit_intent_at >= refresh_completed_at)))),
    UNIQUE (id, account_id, lease_id)
);
CREATE TABLE managed_generation_evidence (
    attempt_id TEXT PRIMARY KEY NOT NULL REFERENCES generation_attempts(id),
    kind TEXT NOT NULL CHECK (kind IN ('used', 'rejected')),
    confirmed_at REAL NOT NULL,
    conflicted INTEGER NOT NULL DEFAULT 0 CHECK (conflicted IN (0, 1)),
    account_digest TEXT NOT NULL,
    cycle TEXT CHECK (cycle IS NULL OR kind = 'used'),
    slot INTEGER CHECK (slot IS NULL OR (cycle IS NOT NULL AND slot > 0))
);
CREATE TABLE reservations (
    account_id TEXT PRIMARY KEY NOT NULL REFERENCES accounts(id),
    lease_id TEXT NOT NULL UNIQUE,
    attempt_id TEXT UNIQUE,
    historical_seq INTEGER CHECK (historical_seq IS NULL OR (historical_seq > 0 AND attempt_id IS NULL)),
    maintenance_claimed_at REAL,
    maintenance_expires_at REAL,
    maintenance_account_digest TEXT,
    CHECK ((maintenance_claimed_at IS NULL AND maintenance_expires_at IS NULL
            AND maintenance_account_digest IS NULL)
        OR (attempt_id IS NULL AND historical_seq IS NULL
            AND maintenance_claimed_at IS NOT NULL AND maintenance_expires_at IS NOT NULL
            AND maintenance_account_digest IS NOT NULL AND maintenance_claimed_at >= 0
            AND maintenance_expires_at > maintenance_claimed_at)),
    FOREIGN KEY (attempt_id, account_id, lease_id) REFERENCES generation_attempts(id, account_id, lease_id)
);
CREATE TABLE held_aliases (
    alias TEXT PRIMARY KEY NOT NULL,
    account_id TEXT NOT NULL REFERENCES reservations(account_id) ON DELETE CASCADE
);
CREATE INDEX held_aliases_account ON held_aliases(account_id);
CREATE TRIGGER retain_historical_hold BEFORE DELETE ON reservations
WHEN OLD.historical_seq IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'historical usage hold requires reconciliation');
END;
{OPEN_ATTEMPT_TRIGGER};
{HISTORICAL_HOLD_UPDATE_GUARD}
"""

SCHEMA += INVENTORY_SCHEMA
