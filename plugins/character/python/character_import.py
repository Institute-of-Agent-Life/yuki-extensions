"""Recover original, validated asset references and actual platform receipts only."""

from character_control import asset, document_revision


def import_history(store, character, *, versions, receipts, read_asset, soul, active_revision, renderer):
    if not character or not active_revision:
        raise ValueError("missing character or active revision")
    revisions = {}
    for row in versions:
        revision, version = row["revision"], row["version"]
        asset(read_asset, character, revision, version)
        if revision in revisions:
            raise ValueError("ambiguous avatar version")
        revisions[revision] = version
    with store.db:
        for revision, version in revisions.items():
            store.register(character, revision, version)
        for receipt in receipts:
            revision = receipt["revision"]
            if (receipt["character"] != character or revisions.get(revision) != receipt["version"]
                    or receipt["status"] not in {"applied", "unsupported", "unknown", "failed", "paused"}):
                raise ValueError("unmatched original receipt")
            key = (character, revision, receipt["platform"], receipt["account"])
            if not all(key) or not receipt["operation"]:
                raise ValueError("missing original destination")
            values = (receipt["operation"], receipt["status"])
            store.db.execute("INSERT OR IGNORE INTO application VALUES (?,?,?,?,?,?)", (*key, *values))
            found = store.db.execute("""SELECT operation,status FROM application
                WHERE character=? AND revision=? AND platform=? AND account=?""", key).fetchone()
            if found != values:
                raise ValueError("conflicting application history")
    disk = document_revision(soul)
    return {"disk": disk, "active": active_revision, "reload_needed": disk != active_revision,
            "renderer": document_revision(renderer), "versions": sorted(revisions)}
