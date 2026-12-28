"""Validate historical character revisions without calling platform mutation APIs."""
import hashlib
import os
import sys
import tempfile


def run(root, output):
    if not __debug__:
        raise RuntimeError("requires assertions")
    sys.path[:0] = [str(root / "ci/v4"), str(root / "plugins/character/python")]
    from case_kit import held_slot
    from character_control import Applications, document_revision
    from character_import import import_history

    held_slot(root, "EXT-058")
    assets = {1: b"first", 2: b"second"}
    versions = [dict(revision=r, version=hashlib.sha256(b).hexdigest()) for r, b in assets.items()]
    receipt = dict(character="ch", platform="chat", account="1", operation="old", status="applied", **versions[0])
    args = dict(versions=versions, receipts=[receipt],
                read_asset=lambda role, revision, version: assets.get(revision),
                soul=b"", active_revision=document_revision(b"active"), renderer=b"renderer config")

    with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as directory:
        path = directory + "/applications.db"
        store = Applications(path)
        snapshot = import_history(store, "ch", **args)
        store.db.close()
        store = Applications(path)
        assert import_history(store, "ch", **args) == snapshot
        assert snapshot["versions"] == [1, 2] and snapshot["reload_needed"]
        assert snapshot["disk"] == document_revision(b"")
        assert snapshot["renderer"] == document_revision(b"renderer config")
        for patch in (dict(receipts=[dict(receipt, status="unknown")]),
                      dict(receipts=[dict(receipt, revision=2)]), dict(read_asset=lambda *args: None)):
            try:
                import_history(store, "ch", **{**args, **patch})
            except ValueError:
                continue
            raise AssertionError("invalid historical source")
        assert store.db.execute("SELECT revision,status FROM application").fetchall() == [(1, "applied")]
        store.db.close()
    return "character-import.json", dict(snapshot=snapshot, platform_requests=0, receipt_revisions=[1])
