"""Durable local ACK and replay over an independently committed Work fixture."""
import asyncio
from pathlib import Path
import runpy
import sqlite3
import sys
import tempfile

sys.path[:0] = [str(Path(__file__).resolve().parents[2] / name)
                for name in ("ci/v4", "plugins/local-agent/python")]
from case_kit import held_slot, write
from yuki_local_agent.relay import Relay


async def verify(root, folder, output):
    fixture = runpy.run_path(str(root / "tests/cases/EXT-012.py"))["fixture"]
    path = folder / "ledger.db"
    delegates, instance = await fixture(path)
    delegates.begin("child", "parent", "guest", {"agent": instance}, grant_key="grant")
    relay = Relay(delegates)

    def event(sequence, kind="progress", execution="first"):
        return dict(type="event", event_id=f"event-{sequence}", sequence=sequence, kind=kind,
                    operation_id="child", execution_id=execution,
                    payload={"acp_message": {"message_id": str(sequence), "text": f"report {sequence}"},
                             "native": {"sessionUpdate": "tool_call"}, "private": "owner-only"})

    db = sqlite3.connect(folder / "work.db")
    db.execute("CREATE TABLE receipts (delivery TEXT PRIMARY KEY, parent TEXT, kind TEXT, execution TEXT)")
    attempts = []

    def admit(key, parent, operation, execution, kind, payload):
        assert (parent, operation) == ("parent", "child")
        attempts.append(key)
        if kind == "revoked":
            assert payload == {}
        with db:
            inserted = db.execute("INSERT OR IGNORE INTO receipts VALUES(?,?,?,?)",
                                  (key, parent, kind, execution)).rowcount
        if len(attempts) == 1:
            raise ConnectionError("lost Work receipt")
        return "committed" if inserted else "already_admitted"

    try:
        question = event(3, "question")
        ack = relay.accept("device", question)
        assert ack == {"type": "ack", "event_id": "event-3"}
        delegates.db.close()
        delegates, instance = await fixture(path)
        relay = Relay(delegates)
        assert relay.accept("device", question) == ack
        for seq in (2, 5, 7, 4):
            relay.accept("device", event(seq))
        relay.accept("device", event(6, execution="second"))
        relay.accept("device", event(8, "turn_end"))
        relay.accept("device", event(9, "completed"))
        page = relay.page("guest", "child", "first", limit=2)
        assert page["recent"] == ["report 7", "report 5", "report 4"]
        assert "owner-only" not in str(page)
        older = relay.page("owner", "child", "first", cursor=page["next_cursor"])
        assert [row["sequence"] for row in older["items"]] == [7, 5, 4, 3, 2]
        assert relay.page("guest", "child", "second")["recent"] == ["report 6"]
        try:
            relay.flush(admit)
        except ConnectionError:
            pass
        else:
            raise AssertionError("expected lost Work receipt")
        delegates.db.close()
        delegates, instance = await fixture(path)
        relay = Relay(delegates)
        relay.flush(admit)
        assert attempts[0] == attempts[1]
        assert db.execute("SELECT kind FROM receipts ORDER BY rowid").fetchall() == [("question",), ("turn_end",)]
        delegates.devices.unshare("owner", "grant", "revoke")
        relay.accept("device", event(10, "question", "second"))
        relay.accept("device", event(11, "completed", "second"))
        relay.flush(admit)
        assert db.execute("SELECT count(*) FROM receipts WHERE kind='revoked'").fetchone()[0] == 1
        relay.clear("child")
        relay.accept("device", event(12, "question"))
        relay.flush(admit)
        assert not relay.page("owner", "child", "first")["items"]
        assert db.execute("SELECT count(*) FROM receipts").fetchone()[0] == 3
        write(output, "relay-barriers.json", dict(local_replay=ack, work_attempts=attempts,
              receipts=db.execute("SELECT * FROM receipts ORDER BY rowid").fetchall(),
              interruption="SQLite reopen and lost response after Work commit"), [])
        write(output, "delegation-progress-late.json", dict(recent=page["recent"],
              cursor=page["next_cursor"], after_revocation="no body", after_clear="empty"), [])
    finally:
        db.close()
        delegates.db.close()


def run(root, output):
    if not __debug__:
        raise RuntimeError("acceptance needs assertions")
    slot = held_slot(root, "EXT-013")
    with tempfile.TemporaryDirectory() as temp:
        asyncio.run(verify(root, Path(temp), output))
    return "relay.json", dict(slot=slot, scope="SQLite fixture, no live provider",
                              pending=["T0501 native approval denial", "Host Work integration"])
