"""A saved endpoint change must not disconnect the active peer or alter its durable journal."""
import asyncio
from dataclasses import replace
import json

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from yuki_agent_connector.config import Config
from yuki_agent_connector.connector import Connector
from yuki_agent_connector.journal import Journal


async def test_original_connection_accepts_late_receipt(tmp_path):
    sent = asyncio.Event()
    changed = asyncio.Event()
    finished = asyncio.Event()

    async def peer(websocket):
        hello = json.loads(await websocket.recv())
        assert hello["protocol_version"] == 5
        message = json.loads(await websocket.recv())
        assert message["event_id"] == "original"
        sent.set()
        await changed.wait()
        await websocket.send(json.dumps({"type": "ack", "event_id": message["event_id"]}))
        await finished.wait()

    config_path = tmp_path / "config.json"
    journal_path = tmp_path / "journal.sqlite3"
    journal = Journal(journal_path, namespace="device")
    journal.begin({"id": "pending", "resource": "terminal", "action": "exec", "run_id": "run"})
    journal.complete("pending", {"result": {"status": "running", "run_id": "run"}})
    journal.append({"type": "terminal_event", "event_id": "original", "operation_id": "pending",
                    "kind": "progress", "result": {"status": "running", "run_id": "run"}})
    try:
        async with asyncio.timeout(10), serve(peer, "127.0.0.1", 0) as server:
            url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/agents/v1/connect"
            config = Config(url, "device", "offline-fixture")
            config.save(config_path)
            connector = Connector(config, journal)
            connector.config_path = config_path
            async with connect(url, proxy=None) as websocket:
                task = asyncio.create_task(connector.connection(websocket))
                try:
                    await sent.wait()
                    assert journal.next_event(0) is not None
                    replace(config, url=url.replace("127.0.0.1", "localhost")).save(config_path)
                    changed.set()
                    while journal.next_event(0) is not None:
                        await asyncio.sleep(.01)
                    assert connector.stream is websocket
                    assert connector.config.url != Config.load(config_path).url
                finally:
                    changed.set()
                    finished.set()
                    await websocket.close()
                    await task
    finally:
        journal.close()
    after = Journal(journal_path, namespace="device")
    try:
        assert after.next_event(0) is None
        assert after.operation("pending")["run_id"] == "run"
    finally:
        after.close()
