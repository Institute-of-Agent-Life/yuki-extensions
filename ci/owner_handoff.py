"""Compare owner-produced references only. No database, filesystem or network access."""
from collections import Counter, defaultdict

OWNERS = tuple(f"EXT-{number:03d}" for number in (31, 39, *range(51, 63), 66, 74))
STATES = {"paid", "unknown", "pending_cleanup", "forgotten", "retired", "new",
          "finished", "running", "quarantined", "pending"}


def compare(source, candidate, watermark):
    """Each input maps an owner to one signed-off inventory at a common cut.

    The caller verifies provenance. Records contain original keys, statuses and
    optional effect IDs and versioned references, never private payloads.
    """
    if not isinstance(watermark, str) or not watermark:
        raise ValueError("a cut is required")
    errors = defaultdict(set)
    reports = {}
    effects = {"original": {}, "imported": {}}

    def index(owner, sheet, side):
        rows = {}
        if sheet.get("owner") != owner:
            errors[owner].add("identity")
        if sheet.get("watermark") != watermark:
            errors[owner].add("watermark")
        for name in ("version", "snapshot"):
            if not isinstance(sheet.get(name), str) or not sheet[name]:
                errors[owner].add(name)
        if not isinstance(sheet.get("records"), list):
            errors[owner].add("missing_records")
            return rows
        for record in sheet["records"]:
            key = record.get("key")
            if not isinstance(key, str) or not key or key in rows:
                errors[owner].add("invalid_key")
                continue
            if record.get("status") not in STATES:
                errors[owner].add("invalid_status")
            effect = record.get("effect")
            if effect is not None:
                if not isinstance(effect, str) or not effect:
                    errors[owner].add("invalid_effect")
                elif effect in effects[side]:
                    errors[owner].add("duplicate_effect")
                    errors[effects[side][effect]].add("duplicate_effect")
                else:
                    effects[side][effect] = owner
            rows[key] = record
        return rows

    for owner in sorted(set(OWNERS) | source.keys() | candidate.keys()):
        original = source.get(owner)
        imported = candidate.get(owner)
        reports[owner] = {}
        if not isinstance(original, dict):
            errors[owner].add("source_missing")
            continue
        if owner not in OWNERS:
            errors[owner].add("reader_pending")
        before = index(owner, original, "original")
        if imported is None and original.get("installed") is False and original.get("records") == []:
            reports[owner]["not_installed"] = True
            continue
        if not isinstance(imported, dict):
            errors[owner].add("missing_owner")
            continue
        after = index(owner, imported, "imported")
        for field in ("version", "snapshot", "installed"):
            if imported.get(field) != original.get(field):
                errors[owner].add(field)
        missing, extra = before.keys() - after.keys(), after.keys() - before.keys()
        if missing:
            errors[owner].add("missing_key")
        if extra:
            errors[owner].add("unexpected_key")
        changed = []
        for key in sorted(before.keys() & after.keys()):
            if before[key] == after[key]:
                continue
            changed.append(key)
            errors[owner].add("record_difference")
            status = before[key].get("status")
            if status in ("forgotten", "retired") and after[key].get("status") != status:
                errors[owner].add(status + "_revived")
        reports[owner].update(original_keys=sorted(before), missing=sorted(missing),
                              extra=sorted(extra), changed=changed,
                              original_counts=dict(Counter(row.get("status") for row in before.values())),
                              counts=dict(Counter(row.get("status") for row in after.values())))
    for owner, report in reports.items():
        report["errors"] = sorted(errors[owner])
    return dict(watermark=watermark, owners=reports, ready=not any(errors.values()))
