"""Repeat a crash-boundary import into a real Relay ledger."""
import asyncio
import json
from pathlib import Path
import runpy
import sys
import tempfile


def reject(call):
    try:
        call()
    except ValueError:
        return
    raise AssertionError("invalid migration accepted")


async def verify(root, path):
    from yuki_local_agent.handoff import Handoff, grant_diff
    from yuki_local_agent.relay import Relay

    fixture = runpy.run_path(str(root / "tests/cases/EXT-012.py"))["fixture"]
    delegates, instance = await fixture(path)
    delegates.begin("child", "parent", "guest", {"agent": instance}, grant_key="grant")
    transfer = Handoff(Relay(delegates))
    operation = dict(id="child", device_id="device", instance_id=instance)
    proof = dict(execution="exec", generation=2, relationship="new", scope_version=1)
    transfer.register(operation, **proof, cancelled=True)
    record = dict(device_id="device", operation_id="child", event_id="finished", kind="completed",
                  payload_json=json.dumps({"status": "ok", "private": "must-not-copy"}))
    transfer.event(record, generation=2, sequence=2)
    delegates.db.close()

    delegates, instance = await fixture(path)
    transfer = Handoff(Relay(delegates))
    db = delegates.db
    try:
        one = lambda q: db.execute(q).fetchone()[0]
        transfer.register(operation, **proof)
        assert one("SELECT issuer FROM migrated_operations") is None
        assert one("SELECT cancelled FROM delegates") == 1
        reject(lambda: transfer.register(operation, **dict(proof, scope_version=None)))
        reject(lambda: transfer.event(record, generation=1, sequence=2))
        new = dict(id="g", instance_id=instance, owner_person_id="owner", grantee_person_id="guest",
                   request_id="grant", revoked_at="2026-10-01", revoke_request_id="withdraw")
        old = dict(new, space_binding_id="group", scope_json="{}", environment_json="{}")
        reject(lambda: grant_diff([old], [dict(new, owner_person_id="other")]))
        for _ in range(2):
            assert transfer.grants([old], [new]) == {"g": "revoked"}
            assert transfer.event(record, generation=2, sequence=2)["event_id"] == "finished"
            assert transfer.contiguous("device") == 0
            assert one("SELECT count(*) FROM relay_pending WHERE status='pending'") == 1
            assert one("SELECT count(*) FROM dispatch") == 0
            assert one("SELECT revoked FROM shares") == "withdraw"
            assert "must-not-copy" not in one("SELECT public FROM relay_events")
        stale = dict(revoked_at=None, revoke_request_id=None)
        assert transfer.grants([dict(old, **stale)], [dict(new, **stale)]) == {"g": "revoked"}
        assert one("SELECT revoked FROM shares") == "withdraw"
        transfer.event(dict(record, event_id="initial", kind="progress"), generation=2, sequence=1)
        assert transfer.contiguous("device") == 2
    finally:
        db.close()


def run(root, output):
    if not __debug__:
        raise RuntimeError("assertions required")
    sys.path[:0] = [str(root / "ci/v4"), str(root / "plugins/local-agent/python")]
    from case_kit import held_slot
    slot = held_slot(root, "EXT-051")
    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(verify(root, Path(folder) / "journal.db"))
    return "native-import.json", dict(slot=slot, pending=1, dispatches=0, scope="server SQLite fixture")
