"""Track receipt dependencies with indexed lookups inside the SQLite write transaction."""
from collections import defaultdict
import json

from cgimg.http_inventory import changes, integer, key, MAX_INT, MAX_INVENTORY, new_epoch, next_usage, revision, validate_row
from cgimg.http_managed_schema import M, timestamp

TABLES = """
CREATE TABLE inventory_epoch (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    value TEXT NOT NULL
);
CREATE TABLE inventory_sources (
    source TEXT PRIMARY KEY NOT NULL,
    sequence TEXT NOT NULL,
    counter INTEGER NOT NULL
);
CREATE TABLE inventory_rows (
    source TEXT NOT NULL REFERENCES inventory_sources(source) ON DELETE CASCADE,
    account_id INTEGER NOT NULL,
    row_revision INTEGER NOT NULL,
    usage_revision INTEGER NOT NULL,
    PRIMARY KEY (source, account_id)
);
"""

# The functions are registered only by the ledger's write transaction. A writer
# outside that boundary must never silently bypass receipt revision accounting.
_DEPENDENCIES = {
    "aliases": ("account_id", "alias"),
    "held_aliases": ("account_id", "alias"),
    "reservations": ("account_id", "NULL"),
    "generation_attempts": ("account_id", "NULL"),
    "managed_generation_evidence": ("(SELECT account_id FROM generation_attempts WHERE id = {row}.attempt_id)", "NULL"),
}


def _triggers():
    for operation, rows in (("INSERT", ("NEW",)), ("UPDATE", ("OLD", "NEW")), ("DELETE", ("OLD",))):
        before = "OLD.payload" if "OLD" in rows else "NULL"
        after = "NEW.payload" if "NEW" in rows else "NULL"
        yield f"""
        CREATE TRIGGER inventory_accounts_{operation} AFTER {operation} ON accounts
        BEGIN SELECT inventory_account_write({before}, {after}); END;
        """
        for table, (identifier, alias) in _DEPENDENCIES.items():
            def column(reference, row):
                return (reference.format(row=row) if "{row}" in reference else
                        reference if reference == "NULL" else f"{row}.{reference}")
            statements = " ".join(f"SELECT inventory_dependency_write({column(identifier, row)}, {column(alias, row)});"
                                  for row in rows)
            yield f"""
            CREATE TRIGGER inventory_{table}_{operation} AFTER {operation} ON {table}
            BEGIN {statements} END;
            """


SCHEMA = TABLES + "".join(_triggers())


def _epoch(db):
    epoch = db.execute("SELECT value FROM inventory_epoch WHERE singleton = 1").fetchone()
    if epoch is None:
        raise ValueError("Managed inventory epoch unavailable")
    return epoch[0]


def _source(db, source):
    saved = db.execute("SELECT sequence, counter FROM inventory_sources WHERE source = ?", (source,)).fetchone()
    if saved is None:
        return 1, 0
    sequence, counter = saved
    if (not isinstance(sequence, str) or not sequence.isascii() or not sequence.isdecimal()
            or len(sequence) > 20 or sequence.startswith("0")):
        raise ValueError("Invalid managed inventory sequence")
    return int(sequence), counter


def view(db, source, now):
    sequence, counter = _source(db, source)
    version = revision(_epoch(db), sequence, counter)
    return {"inventory_revision": version, "as_of": timestamp(now, timespec="microseconds")}, counter


def initialize(db):
    """Install a new epoch and rebuild revision baselines from the current ledger."""
    db.execute("DELETE FROM inventory_sources")
    db.execute("INSERT OR REPLACE INTO inventory_epoch VALUES (1, ?)", (new_epoch(),))
    writes = Writes(db)
    for payload, in db.execute("SELECT payload FROM accounts WHERE source_instance IS NOT NULL"):
        writes.account(None, payload)
    writes.flush()


class Writes:
    def __init__(self, db):
        self.db = db
        self.accounts = {}
        self.identifiers = set()
        self.aliases = set()
        self.flushing = False
        db.create_function("inventory_account_write", 2, self.account)
        db.create_function("inventory_dependency_write", 2, self.dependency)

    def account(self, before, after):
        if self.flushing:
            return
        before = json.loads(before) if before else None
        after = json.loads(after) if after else None
        old_key, new_key = key(before), key(after)
        for managed_key in {old_key, new_key} - {None}:
            old = before if old_key == managed_key else None
            new = after if new_key == managed_key else None
            # Preserve the state before the first write to this key in the transaction.
            previous, _ = self.accounts.get(managed_key, (old, None))
            self.accounts[managed_key] = previous, new

    def dependency(self, identifier, alias):
        if identifier is not None:
            self.identifiers.add(identifier)
        if alias is not None:
            self.aliases.add(alias)

    def flush(self):
        if not (self.accounts or self.identifiers or self.aliases):
            return
        touched = set(self.identifiers)
        for alias in self.aliases:
            touched.update(row[0] for row in self.db.execute("SELECT account_id FROM aliases WHERE alias = ?", (alias,)))
        dependent_rows = {}
        for identifier in touched:
            found = self.db.execute("SELECT source_instance, source_account_id, payload FROM accounts WHERE id = ?",
                                    (identifier,)).fetchone()
            if found is not None and found[0] is not None:
                dependent_rows[found[:2]] = found[2]
        mutations = defaultdict(list)
        for managed_key, (before, after) in self.accounts.items():
            if before is None and after is None:
                continue
            inventory, receipt, usage = changes(before, after)
            if receipt or managed_key in dependent_rows:
                mutations[managed_key[0]].append((managed_key[1], inventory, usage, before is None, after))
        for managed_key in dependent_rows.keys() - self.accounts.keys():
            mutations[managed_key[0]].append((managed_key[1], False, False, False,
                                               json.loads(dependent_rows[managed_key])))
        for source, writes in mutations.items():
            sequence, counter = _source(self.db, source)
            revision(_epoch(self.db), sequence, counter)
            sequence += any(item[1] for item in writes)
            next_counter = counter + 1
            if (not integer(sequence, 1, MAX_INVENTORY)
                    or not integer(next_counter, 1, MAX_INT)):
                raise ValueError("Managed inventory revision exhausted")
            self.db.execute("""
                INSERT INTO inventory_sources VALUES (?, ?, ?)
                ON CONFLICT (source) DO UPDATE SET sequence=excluded.sequence, counter=excluded.counter
            """, (source, str(sequence), next_counter))
            self.flushing = True
            try:
                for account, _, usage, new, row in writes:
                    if row is None:
                        continue
                    saved = self.db.execute("""
                        SELECT row_revision, usage_revision FROM inventory_rows WHERE source = ? AND account_id = ?
                    """, (source, account)).fetchone()
                    if saved is not None:
                        validate_row(saved, counter)
                    elif not new:
                        raise ValueError("Managed receipt revision unavailable")
                    updated = next_usage(saved[1] if saved else None, row, usage, new)
                    if row[M].get("usage_revision", 0) != updated:
                        row[M]["usage_revision"] = updated
                        self.db.execute("""
                            UPDATE accounts SET payload = ?
                            WHERE source_instance = ? AND source_account_id = ?
                        """, (json.dumps(row, separators=(",", ":")), source, account))
                    self.db.execute("""
                        INSERT INTO inventory_rows VALUES (?, ?, ?, ?)
                        ON CONFLICT (source, account_id) DO UPDATE
                        SET row_revision=excluded.row_revision, usage_revision=excluded.usage_revision
                    """, (source, account, next_counter, updated))
            finally:
                self.flushing = False
        self.accounts.clear()
        self.identifiers.clear()
        self.aliases.clear()
