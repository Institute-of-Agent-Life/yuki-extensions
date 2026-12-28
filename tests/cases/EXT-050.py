"""Contract routes and grant, question and stop behavior against isolated device state."""
import asyncio
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace

sys.path[:0] = [str(Path(__file__).resolve().parents[2] / p)
                for p in ("ci/v4", "plugins/local-agent/python")]
from case_kit import held_slot
from yuki_local_agent.computer import FileRoute
from yuki_local_agent.delegation import Delegations
from yuki_local_agent.devices import Binding, Devices
from yuki_local_agent.sharing import ShareService


def refused(call):
    try:
        call()
    except (ValueError, PermissionError):
        return
    raise AssertionError("unauthorized operation accepted")


async def checks(path):
    binding = Binding("local", "installation", "service", "owner")
    people = {"owner": "owner", "guest": "guest", "merged": "guest", "recipient": "recipient"}
    auth = SimpleNamespace(
        current=lambda b: b == binding,
        same_person=lambda left, right: left in people and people[left] == people.get(right),
        allow_inbox=lambda owner, device, person: person == "recipient",
        allow_share=lambda owner, instance, person, action: person == "guest" and action == "prompt",
    )
    devices = Devices(path, auth)
    try:
        peer = await devices.attach(binding, None, dict(
            type="hello", protocol_version=5, device_id="local",
            instances=[dict(id="one", driver="acp", label="local", capabilities=["prompt", "scope"])],
            device_capabilities=dict(full_access=True, receive_files=True, fetch_files=True)))
        delegates = Delegations(devices)
        api = ShareService(delegates, people.get, lambda _: [])
        instance = devices.catalog("owner")["instances"][0]["id"]
        agent = dict(request_id="grant", instance_id=instance, label="coding", grantee_person_id="merged")
        assert api.overview("owner")["candidates"] == []
        refused(lambda: api.publish("guest", agent))
        refused(lambda: api.publish("owner", dict(agent, grantee_person_id="disabled")))
        view = api.publish("owner", agent)
        assert api.publish("owner", agent) == view
        refused(lambda: api.publish("owner", dict(agent, label="changed")))
        assert api.overview("guest")["received"][0]["label"] == "coding"
        inbox = dict(request_id="files", device_id="local", access="receive_files",
                     grantee_person_id="recipient", label="inbox")
        refused(lambda: api.publish("owner", dict(inbox, access="full_access")))
        api.publish("owner", inbox)
        route = FileRoute("local", "fetch_files", "recipient", "files", "existing.txt")
        api.computers.check_file("transfer", route)
        refused(lambda: api.computers.terminal("recipient", "local", "run", "exec"))
        refused(lambda: delegates.begin("blocked", "work", "recipient", {"agent": instance}, grant_key="files"))
        api.revoke("owner", "files", "revoke-files")
        refused(lambda: api.computers.check_file("transfer", route))
        delegates.begin("run", "work", "guest", {"agent": instance}, grant_key="grant")
        delegates.ask("run", "tool", "permission", "write")
        delegates.ask("run", "business", "question", "title")
        assert [r["id"] for r in api.requests("owner")] == ["tool"]
        assert not api.requests("guest")
        refused(lambda: api.answer("guest", "tool", "answer"))
        api.answer("owner", "tool", "answer")
        assert [r["id"] for r in delegates.waiting("guest")] == ["business"]
        refused(lambda: api.stop("guest", "grant", "run"))
        assert api.stop("owner", "grant", "run") == "requested"
        assert not delegates.load("run")["stopped"]
        delegates.cancel("run", confirmed=True)
        assert api.stop("owner", "grant", "run") == "confirmed"
        devices.connections.detach(peer)
        assert api.overview("guest")["received"][0]["state"] == "active"
        api.revoke("owner", "grant", "revoke-agent")
        assert api.overview("guest")["received"][0]["state"] == "revoked"
        refused(lambda: delegates.require_grant("grant", "guest", instance))
        assert not devices.granted("recipient", instance)
    finally:
        devices.db.close()


def run(root, output):
    if not __debug__:
        raise RuntimeError("acceptance needs assertions")
    slot = held_slot(root, "EXT-050")
    raw = (root / "plugins/client/python/yuki/client_api/client-api.openapi.json").read_bytes()
    if sha256(raw).hexdigest() != "cfcfefa451b4802388c3d5a6600bd941cd2c3fd09eba4ea5b71bb12be8008141":
        raise ValueError("client contract changed")
    paths = json.loads(raw)["paths"]
    routes = json.loads((root / "compat/desktop5/client-routes.json").read_bytes())
    assert len({(op["path"], op["method"]) for op in routes}) == 31
    for op in routes:
        if op["method"] != "WEBSOCKET":
            assert paths[op["path"]][op["method"].lower()]["operationId"] == op["operation_id"]
        else:
            assert op["path"] == "/client/v1/computer/display"
    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(checks(Path(folder) / "grants.db"))
    agent = [route for route in routes if "/agent-shares" in route["path"]]
    (output / "desktop-computer-routes.json").write_text(json.dumps({
        "contract": [route for route in routes if route not in agent],
        "fixture": "inbox transfer, permission change and terminal exclusion",
        "pending": ["live WebSocket/QQ", "snapshot meta and Host delivery"]}))
    return "agent-shares-routes.json", dict(slot=slot, contract=agent, scope="local ledger and Host fixtures",
                                            pending=["real Client API dispatch", "live native operation"])
