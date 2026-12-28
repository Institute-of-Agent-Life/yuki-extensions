"""Protocol 5 through the mounted ASGI routes, with a loopback peer and a fixture Host authority."""
import asyncio
from dataclasses import replace
import json
import socket

import httpx
import pytest
import uvicorn
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from yuki_local_agent.devices import Binding, Devices
from yuki_local_agent.routes import Routes
from yuki_local_agent.wire import Catalog


class Authority:
    binding = Binding("device", "installation", "service", "source-person")

    async def authenticate(self, socket):
        return self.binding

    def current(self, binding):
        return binding == self.binding

    async def person(self, scope):
        return self.binding.owner

    def same_person(self, actor, owner):
        return actor == owner or (actor == "merged" and owner == "source-person")

    def allow_share(self, actor, instance, person, action):
        return action == "observe" and person == "viewer"

    def allow_dispatch(self, actor, bound, instance, command):
        return command["action"] == "observe"


HELLO = dict(type="hello", device_id="device", protocol_version=5,
             device_capabilities={"receive_files": True, "fetch_files": True}, instances=[])
ITEM = dict(id="worker", driver="acp", label="Fixture", capabilities=["observe"], status="available")


async def test_device_routes(tmp_path):
    authority = Authority()
    bridge = Devices(tmp_path / "devices.db", authority)
    routes = Routes(bridge)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=routes), base_url="http://localhost") as client:
        listing = (await client.get("/agents/v1/devices")).json()
        assert listing == dict(devices=[], instances=[], min_connector_protocol=5, connector_protocol=5)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        endpoint = f"ws://127.0.0.1:{listener.getsockname()[1]}/agents/v1/connect"
        server = uvicorn.Server(uvicorn.Config(routes, lifespan="off", ws="websockets-sansio",
                                               log_level="error", access_log=False))
        serve = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(18):
                while not server.started:
                    if serve.done():
                        await serve
                    await asyncio.sleep(.01)
                for invalid in (4, 6, None, 5.0, "5"):
                    async with connect(endpoint, proxy=None) as remote:
                        await remote.send(json.dumps({**HELLO, "protocol_version": invalid}))
                        with pytest.raises(ConnectionClosed):
                            await remote.recv()
                        assert remote.close_code == 1008 and remote.close_reason == "unsupported_connector_protocol"
                async with connect(endpoint, proxy=None) as remote:
                    await remote.send(json.dumps(HELLO))
                    await remote.send(json.dumps(dict(type="ping")))
                    assert json.loads(await remote.recv()) == {"type": "pong"}
                    owner = bridge.catalog("merged")
                    assert not owner["instances"] and owner["devices"][0]["device_capabilities"]["fetch_files"]
                    assert not bridge.catalog("new-account")["devices"]
                    update = dict(type="catalog", instances=[ITEM], device_capabilities={"receive_files": True})
                    await remote.send(json.dumps(update))
                    assert json.loads(await remote.recv()) == {"type": "catalog_ack"}
                    owner = bridge.catalog("merged")
                    instance = owner["instances"][0]["id"]
                    assert not owner["devices"][0]["device_capabilities"]["fetch_files"]
                    bridge.share("merged", instance, "viewer", "observe", "grant")
                    assert bridge.catalog("viewer")["instances"][0]["online"]
                    command = dict(id="original", instance_id="worker", action="observe")
                    first = asyncio.create_task(bridge.dispatch("viewer", instance, command))
                    assert json.loads(await remote.recv()) == command
                    second = asyncio.create_task(bridge.dispatch("viewer", instance, command))
                    await asyncio.sleep(.01)
                    await remote.send(json.dumps(dict(type="response", id="original", result={"ok": True})))
                    assert await first == await second == {"ok": True}
                    bridge.unshare("merged", "grant", "revoke")
                    assert not bridge.catalog("viewer")["instances"]
                    with pytest.raises(PermissionError):
                        await bridge.dispatch("viewer", instance, command)
                    old = bridge.connections.get("device")
                    uncertain = {**command, "id": "uncertain"}
                    pending = asyncio.create_task(bridge.dispatch("merged", instance, uncertain))
                    assert json.loads(await remote.recv()) == uncertain
                    async with connect(endpoint, proxy=None) as replacement:
                        hello = {**HELLO, "device_capabilities": {}, "instances": [ITEM]}
                        await replacement.send(json.dumps(hello))
                        await replacement.send(json.dumps(dict(type="ping")))
                        assert json.loads(await replacement.recv()) == {"type": "pong"}
                        assert await pending == {"status": "unknown"}
                        assert await bridge.dispatch("merged", instance, uncertain) == {"status": "unknown"}
                        assert not bridge.update(old, Catalog.parse("device", update, hello=False), update)
                        assert not bridge.catalog("merged")["devices"][0]["device_capabilities"]["receive_files"]
                        with pytest.raises(PermissionError):
                            bridge.register(replace(authority.binding, purpose="chat"))
                        await bridge.revoke("merged", "device", "revoke-device")
                        assert not bridge.catalog("merged")["devices"]
        finally:
            server.should_exit = True
            await serve
            bridge.db.close()


async def test_wrong_purpose_closes_before_hello(tmp_path):
    authority = Authority()
    authority.binding = replace(authority.binding, purpose="chat")
    bridge = Devices(tmp_path / "devices.db", authority)
    events = []

    async def collect(message):
        events.append(message)

    async def request():
        return {"type": "websocket.connect"}

    try:
        await Routes(bridge)({"type": "websocket", "path": "/agents/v1/connect"}, request, collect)
        assert events == [{"type": "websocket.close", "code": 4401, "reason": ""}]
    finally:
        bridge.db.close()
