import sqlite3
import sys
import tempfile
from pathlib import Path
from contextlib import closing


def run(root, output):
    if not __debug__:
        raise RuntimeError("assertions required")
    sys.path[:0] = [str(root / "ci/v4"), str(root / "plugins/client/python")]
    from case_kit import held_slot
    from yuki.entry_history import EntryHistory
    slot = held_slot(root, "EXT-052")
    devices = [dict(id=k, person_id="p", installation=k + "-installation", purpose="app",
                    revoked_at="2026-12-01" if k == "c" else None, token_hash="excluded")
               for k in "abc"]
    base = dict(device_id="a", person_id="p", installation="a-installation", thread="acp-1",
                request_id="original")
    rows = [
        dict(base, category="input", prompt_id="prompt", disposition="accepted", event_id=9),
        dict(base, category="move", receipt_id="move-1", position=4),
        dict(base, category="cursor", position=17),
        dict(base, category="cursor", thread="acp-2", position=1),
        dict(base, category="cursor", device_id="b", installation="b-installation", position=6),
        dict(base, category="cancel", event_id=9, affected_json='["child"]', withdrawn=True),
        dict(base, category="update", operation_id="op", target={"version": "1"}, token="excluded",
             status="running", device_id="c", installation="c-installation"),
        dict(base, category="grant", owner_person_id="p", grantee_person_id="g", access="read",
             revoked_at="2026-12-01", revoke_request_id="revoke"),
    ]
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "entries.db"
        with closing(sqlite3.connect(path)) as db:
            assert EntryHistory(db).import_rows(devices, rows) == len(rows)
        with closing(sqlite3.connect(path)) as db:
            history = EntryHistory(db)
            assert history.import_rows(devices, rows) == 0
            assert history.import_rows([dict(devices[2], revoked_at=None)], []) == 0
            assert db.execute("SELECT revoked FROM entry_devices WHERE device='c'").fetchone()[0] == "2026-12-01"
            for row in rows:
                result = history.receipt("p", row["installation"], row["device_id"], row["thread"],
                                         row["category"], "original")
                assert result and all(row[k] == v for k, v in result.items() if k != "target_sha256")
            for bad in (dict(rows[0], installation="different"), dict(rows[0], disposition="pending"),
                        dict(rows[-1], category="agent_grant"), dict(rows[-1], owner_person_id="other")):
                try:
                    history.import_rows([], [dict(rows[1], request_id="rollback"), bad])
                except (ValueError, PermissionError):
                    pass
                else:
                    raise AssertionError("conflicting history accepted")
                assert not db.execute("SELECT 1 FROM entry_history WHERE request='rollback'").fetchone()
            assert "excluded" not in "".join(db.iterdump())
    return "client-entry-import.json", dict(slot=slot, receipts=len(rows), scope="read-only history fixture")
