"""Store managed revisions in the same JSON replacement as the account rows."""
from collections import defaultdict

from cgimg.http_inventory import changes, integer, key, MAX_INT, MAX_INVENTORY, new_epoch, next_usage, revision, validate_row
from cgimg.http_managed_schema import L, M, _binding_aliases, timestamp

FIELD = "_cgimg_inventory"


def fresh():
    return {"epoch": new_epoch(), "sources": {}}


def _source(meta, source):
    return meta["sources"].get(source, {"sequence": 1, "counter": 0, "rows": {}})


def validate(meta, rows):
    if not isinstance(meta, dict) or not isinstance(meta.get("sources"), dict):
        raise ValueError("Managed inventory metadata unavailable")
    revision(meta.get("epoch"), 1, 0)
    for entry in meta["sources"].values():
        if (not isinstance(entry, dict) or not isinstance(entry.get("rows"), dict)
                or not integer(entry.get("sequence"), 1, MAX_INVENTORY)
                or not integer(entry.get("counter"), 0, MAX_INT)):
            raise ValueError("Managed inventory metadata unavailable")
        for pair in entry["rows"].values():
            validate_row(pair, entry["counter"])
    for row in rows:
        if managed_key := key(row):
            source, account = managed_key
            pair = _source(meta, source)["rows"].get(str(account))
            if pair is None or row[M].get("usage_revision", 0) != pair[1]:
                raise ValueError("Managed receipt metadata unavailable")


def view(meta, source, now):
    data = _source(meta, source)
    return {"inventory_revision": revision(meta["epoch"], data["sequence"], data["counter"]),
            "as_of": timestamp(now, timespec="microseconds")}, data["rows"]


def _lease_facts(rows):
    by_alias = defaultdict(dict)
    for row in rows:
        if L in row:
            for alias in _binding_aliases(row):
                by_alias[alias][row.get("_cgimg_http_id")] = row[L]
    return by_alias


def advance(meta, before, after):
    previous = {k: row for row in before if (k := key(row)) is not None}
    current = {k: row for row in after if (k := key(row)) is not None}
    old_aliases, new_aliases = _lease_facts(before), _lease_facts(after)
    changed_aliases = {alias for alias in old_aliases.keys() | new_aliases.keys()
                       if old_aliases.get(alias) != new_aliases.get(alias)}
    mutations = defaultdict(list)
    for source, account in previous.keys() | current.keys():
        prior, row = previous.get((source, account)), current.get((source, account))
        inventory, receipt, usage = changes(prior, row)
        if receipt or (changed_aliases and row and changed_aliases & _binding_aliases(row)):
            mutations[source].append((account, inventory, usage, prior, row))
    for source, writes in mutations.items():
        data = meta["sources"].setdefault(source, _source(meta, source))
        sequence = data["sequence"] + any(item[1] for item in writes)
        counter = data["counter"] + 1
        if not integer(counter, 1, MAX_INT) or not integer(sequence, 1, MAX_INVENTORY):
            raise ValueError("Managed inventory revision exhausted")
        data.update(sequence=sequence, counter=counter)
        for account, _, usage, prior, row in writes:
            if row is None:
                continue  # Keep the previous revision to fence deletion and recreation.
            account = str(account)
            versions = data["rows"].get(account)
            usage_revision = next_usage(versions[1] if versions else None, row, usage, prior is None)
            row[M]["usage_revision"] = usage_revision
            data["rows"][account] = [counter, usage_revision]
    return meta
