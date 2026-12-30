"""EXT-046. Exercise the real Client and Agent routes with local protocol peers only."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
import runpy
import socket
import socketserver
import sys
from pathlib import Path
import tempfile
import threading

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from assembled_backend import Candidate, check, key
from backend_profiles import wait
from backend_replays import merge_checks, record

COMPUTER = "/client/v1/computer"
VERSION = b"RFB 003.008\n"
FILE = b"isolated data\x00\xff"


@contextmanager
def manager(host):
    calls = []
    snapshot = key()

    class Peer(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(8)
            frame = json.loads(self.rfile.readline(262145))
            method, args = frame["method"], frame["args"]
            calls.append(method)
            if method == "display_stream":
                self.wfile.write(b"{}\n" + VERSION)
                if self.rfile.read(24) == VERSION + b"\x01\x01\x03" + bytes(9):
                    self.wfile.write(b"refreshed")
                return
            content = b""
            if method == "files_read":
                check(args["path"] == "fixture", "unexpected file selector")
                content = FILE
            result = {
                "environment_status": dict(ready=True, active_runs=[], snapshots=[]),
                "display_status": dict(display="available"),
                "tabs_list": dict(tabs=[]),
                "control_get": dict(control=dict(holder="none"), help_requests=[]),
                "control_request_get": dict(error="unknown_request"),
                "control_set": dict(control=dict(holder="human", private_marker="local-only")),
                "display_wake": dict(ready=True),
                "display_sleep": dict(ready=False),
                "environment_snapshot": dict(snapshot=dict(id=snapshot, state="ready")),
                "environment_restore": dict(restore=dict(snapshot_id=args.get("snapshot_id"), state="done")),
                "files_list": dict(items=[dict(name="fixture", size=len(FILE))], next_after=None),
                "files_read": dict(name="fixture", size=len(content), sha256=hashlib.sha256(content).hexdigest()),
            }[method]
            self.wfile.write(json.dumps(result).encode() + b"\n" + content)

    variable = "YUKI_ENV_MANAGER_SOCKET"
    check(variable not in host.env, "expected a fresh Host without a Manager")
    with tempfile.TemporaryDirectory(prefix="mgr-") as folder:
        path = os.path.join(folder, "local.sock")
        with socketserver.ThreadingUnixStreamServer(path, Peer) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            host.env[variable] = path
            try:
                yield calls, snapshot
            finally:
                host.env.pop(variable)
                server.shutdown()
                thread.join()


def display(host, client, token, upgrade):
    ticket = client(COMPUTER + "/display-tickets", token, method="POST")
    check(ticket["ws_path"] == COMPUTER + "/display", "unexpected display route")
    with upgrade(host, ticket["ws_path"], 101, ticket=ticket["ticket"]) as (send, receive):
        def read(size):
            data = b""
            while len(data) < size:
                opcode, chunk = receive()
                check(opcode == 130 and chunk, "missing display frame")
                data += chunk
            return data

        check(read(len(VERSION)) == VERSION, "Manager handshake lost")
        # Without a control lease only refresh may reach the isolated Manager.
        send(VERSION[:5])
        send(VERSION[5:] + b"\x01\x01\x04\x01" + bytes(6) + b"\x03" + bytes(9))
        check(read(9) == b"refreshed", "passive display input handling failed")
    with upgrade(host, ticket["ws_path"], 403, ticket=ticket["ticket"]):
        pass
    record(host, COMPUTER + "/display-tickets", alternative="ticket opens one binary stream, reuse rejected with 403")


def computer(host, client, token, visitor, upgrade, calls, snapshot):
    before = list(calls)
    client(COMPUTER, visitor, want=403)
    for path in ("files", "files/content"):
        client(COMPUTER + "/" + path, visitor, query=dict(path="fixture"), want=403)
    for path in ("control", "wake", "sleep", "snapshots", "restore", "display-tickets"):
        client(COMPUTER + "/" + path, visitor, dict(request_id=key()), want=403, problem="forbidden")
    client(COMPUTER + "/snowluma/display-tickets", token, method="POST", want=404)
    record(host, COMPUTER + "/display-tickets", error=403, problem="forbidden")
    for route, invalid in [
        ("wake", dict(action="wake")),
        ("sleep", dict(confirm_active_work_tabs="invalid")),
        ("snapshots", dict(note="x" * 501)),
        ("restore", dict(snapshot_id="invalid")),
        ("control", dict(action="return")),
    ]:
        client(COMPUTER + "/" + route, token, dict(request_id=key(), **invalid),
               want=422, problem="validation_error")
    client(COMPUTER + "/files", token, query=dict(limit=0), want=422, problem="validation_error")
    client(COMPUTER + "/files/content", token, query=dict(path=""), want=422, problem="validation_error")
    check(calls == before, "unauthorized, invalid or unconfigured request reached the Manager")
    status = client(COMPUTER, token)
    check(status["environment"] == "running" and status["display"] == "available"
          and not status["snowluma_display"], "wrong isolated environment")
    listing = client(COMPUTER + "/files", token)
    check(listing["items"] == [dict(name="fixture", size=len(FILE))] and listing["next_cursor"] is None,
          "Manager file listing mismatch")
    content, etag = client(COMPUTER + "/files/content", token, query=dict(path="fixture"), binary=True)
    check(content == FILE and etag == '"' + hashlib.sha256(FILE).hexdigest() + '"',
          "binary file changed in transit")
    display(host, client, token, upgrade)
    for route, method, fields, expected in [
        ("wake", "display_wake", {}, dict(ready=True)),
        ("control", "control_set", dict(action="take"), dict(control=dict(holder="human"))),
        ("snapshots", "environment_snapshot", dict(note="fixture"), dict(snapshot=dict(id=snapshot, state="ready"))),
        ("sleep", "display_sleep", dict(confirm_active_work_tabs=True), dict(ready=False)),
        ("restore", "environment_restore", dict(snapshot_id=snapshot, confirm_active_work=True),
         dict(restore=dict(snapshot_id=snapshot, state="done"))),
    ]:
        request = dict(request_id=key(), **fields)
        for _ in range(2):
            check(client(COMPUTER + "/" + route, token, request) == expected, "wrong Manager result: " + route)
        check(calls.count(method) == 1, "Manager effect repeated: " + route)
        receipt = client("/client/v1/requests/{request_id}", token, params=dict(request_id=request["request_id"]))
        check(receipt["result"] == expected, "lost Manager receipt: " + route)
        other = "/sleep" if route == "wake" else "/wake"
        client(COMPUTER + other, token, dict(request_id=request["request_id"]), want=409,
               problem="request_conflict")
        check(calls.count(method) == 1, "conflict changed the original Manager effect")


def sessions(host, client, token, visitor, upgrade):
    person = client("/client/v1/me", token)["person_id"]
    connector = host.pair(person, "connector")
    device = connector["device_id"]
    devices = "/agents/v1/devices"
    route = "/agents/v1/instances/{instance_id}/sessions"
    for name in ("operations", "terminals"):
        client("/agents/v1/" + name, token, query=dict(limit=0), want=422, problem="validation_error")
    entry = dict(id="local-list", label="Local sessions", driver="test", capabilities=["list"])
    with upgrade(host, "/agents/v1/connect", 101, token=connector["token"]) as (send, receive):
        def reply():
            opcode, data = receive()
            check(opcode == 129, "expected connector JSON")
            return json.loads(data)

        send(dict(type="hello", protocol_version=5, device_id=device, instances=[entry]))
        send(dict(type="ping"))
        check(reply() == dict(type="pong"), "connector heartbeat missing")
        instance, = [row for row in client(devices, token)["instances"] if row["device_id"] == device]
        check(instance["online"] and instance["local_id"] == entry["id"], "wrong wire directory")
        params = dict(instance_id=instance["id"])
        client(route, visitor, params=params, want=404)
        with ThreadPoolExecutor(max_workers=1) as pool:
            original = None
            for _ in range(2):
                future = pool.submit(client, route, token, params=params)
                command = reply()
                check(command["type"] == "command" and command["action"] == "list"
                      and command["instance_id"] == entry["id"], "wrong instance dispatch")
                payload = dict(sessions=[dict(id="private-native-id", title="fixture")])
                send(dict(type="response", id=command["id"], result=payload))
                listing = future.result(timeout=10)
                row, = listing["sessions"]
                check(listing["instance_id"] == instance["id"] and row["title"] == "fixture"
                      and row["id"] and "private-native-id" not in json.dumps(listing), "session mapping lost")
                if original:
                    check(row["id"] == original, "session ID changed on repeated listing")
                original = row["id"]
        send(dict(type="catalog", instances=[]))
        check(reply() == dict(type="catalog_ack"), "catalog removal not acknowledged")
        client(route, token, params=params, want=404)


def paired(host, client, person, purpose):
    route = "/agents/v1/pair" if purpose == "connector" else "/client/v1/pair"
    other = "/client/v1/pair" if purpose == "connector" else "/agents/v1/pair"
    issued = host.op("personal", "issue", person, key(), purpose)
    body = dict(code=issued["code"], device_label="receipt fixture")
    client(route, body=dict(body, device_label=""), want=422, problem="validation_error")
    client(other, body=body, want=401, problem="unauthenticated")
    result = client(route, body=body)
    check(result["device_id"] and result["token"], "valid pairing was consumed by a refused attempt")
    client(route, body=body, want=401, problem="unauthenticated")
    record(host, route, alternative="fresh code accepted once after wrong-purpose and invalid-label refusals")
    record(host, route, error=401, problem="unauthenticated")
    record(host, route, error=422, problem="validation_error")
    return result


def update_receipts(host, client, person, token, visitor):
    # These are offer and receipt records only. Neither an installer nor a deployment is started.
    prefix = "/client/v1/updates/"
    sync, claim, result = (prefix + name for name in ("sync", "claim", "result"))
    target = dict(id="desktop", scope="device", label="Desktop", current="1",
                  available="2", detail="local", reference="isolated-v2")
    body = dict(targets=[target])
    check(client(sync, token, body) == dict(pending=[]), "sync selected an update")
    offers = host.op("personal", "update-inventory", person)["targets"]
    offer, = offers
    check(client(sync, token, body) == dict(pending=[])
          and host.op("personal", "update-inventory", person)["targets"] == offers,
          "identical catalog changed its offer key")
    client(sync, token, dict(targets=[target, target]), want=422, problem="validation_error")
    request = key()
    approve = ("personal", "approve-update", person, request, offer["token"], "--ttl", "600")
    selected = host.op(*approve)
    op = dict(operation_id=selected["operation_id"])
    pending, = client(sync, token, body)["pending"]
    check(pending["operation_id"] == op["operation_id"] and pending["status"] == "pending"
          and client(sync, token, body)["pending"] == [pending], "sync duplicated the approved operation")
    record(host, sync, alternative="identical catalog retains one offer and one pending operation")
    check(client(claim, visitor, op) == {"claimed": False}, "another installer took the operation")
    check(client(claim, token, op) == {"claimed": True}, "owner could not claim original operation")
    check(client(claim, token, op) == {"claimed": False}, "same operation claimed twice")
    record(host, claim, error=200, problem="claimed=false")
    client(result, token, dict(op, status="invalid", detail="fixture"), want=422, problem="validation_error")
    report = dict(op, status="succeeded", detail="receipt fixture")
    check(client(result, visitor, report) == {"recorded": False}, "foreign completion accepted")
    for _ in range(2):
        check(client(result, token, report) == {"recorded": True}, "completion replay changed")
    check(client(result, token, dict(report, status="failed")) == {"recorded": False},
          "conflicting completion overwrote success")
    check(client(sync, token, body) == {"pending": []}, "completed offer reappeared")
    original = host.op(*approve)
    check(original["operation_id"] == op["operation_id"] and original["status"] == report["status"]
          and original["detail"] == report["detail"], "operator lost original completion")


def device_receipts(host, client, visitor):
    client("/admin/v1/devices/{identity}/revoke", host.env["YUKI_TEST_OPERATOR"], dict(request_id=key()),
           params=dict(identity=key()), want=404, problem="not_found")
    person = key()
    host.op("person", "create", person)
    token = paired(host, client, person, "chat")["token"]
    connector = paired(host, client, person, "connector")
    update_receipts(host, client, person, token, visitor)
    grants = "/client/v1/computer-access"
    revoke = grants + "/{identity}/revoke"
    recipient = client("/client/v1/me", visitor)["person_id"]
    publish = dict(request_id=key(), device_id=connector["device_id"], grantee_person_id=recipient,
                   access="receive_files", label="device receipt")
    grant = client(grants, token, publish)
    target = dict(identity=grant["id"])
    body = dict(request_id=key())
    client(revoke, visitor, body, params=target, want=404, problem="not_found")
    client(revoke, token, dict(request_id=publish["request_id"]), params=target,
           want=409, problem="request_conflict")
    ended = client(revoke, token, body, params=target)
    check(ended["state"] == "revoked" and client(revoke, token, body, params=target) == ended
          and client(grants, token, publish) == ended, "grant replay revived revoked access")
    route = "/client/v1/devices/{identity}"
    sibling = host.pair(person)
    device = dict(identity=sibling["device_id"])
    client(route, visitor, method="DELETE", params=device, want=404, problem="not_found")
    for _ in range(2):
        check(client(route, token, method="DELETE", params=device) == dict(device_id=device["identity"], revoked=True),
              "device revocation was not idempotent")
        client("/client/v1/me", sibling["token"], want=401, problem="unauthenticated")
    record(host, route, method="DELETE", alternative="same device revoked twice, verifier remains unusable")
    delete = route + "/delete"
    request = dict(request_id=key())
    client(delete, token, dict(request_id="invalid"), params=device, want=422, problem="validation_error")
    check(client(delete, token, request, params=device)["deleted"], "revoked device not removed")
    check(client(delete, token, request, params=device)["replay"], "deletion lost its original receipt")
    client(delete, token, dict(request_id=key()), params=device, want=404, problem="not_found")


def exercise(root, host, client, token, visitor_token, admin):
    check(host.port is None, "Manager setup requires the stopped disposable Host")
    upgrade = runpy.run_path(str(root / "tests/cases/EXT-046.py"))["upgrade"]
    with manager(host) as (calls, snapshot), host.running():
        computer(host, client, token, visitor_token, upgrade, calls, snapshot)
        sessions(host, client, token, visitor_token, upgrade)
        device_receipts(host, client, visitor_token)
    terminal_profile(host, upgrade)
    return dict(manager="isolated Unix socket", manager_methods=sorted(set(calls)),
                connector="loopback wire 5", terminal="Host tool receipt with isolated model and stdio Manager",
                unconfigured_snowluma_ticket=404)


def manager_stdio(path):
    """Only accept one deterministic terminal fixture. No command is executed."""
    def send(**fields):
        print(json.dumps(dict(jsonrpc="2.0", **fields)), flush=True)

    def receive():
        return json.loads(sys.stdin.buffer.readline(1048576))

    binding = json.loads(os.environ["YUKI_PLUGIN_BINDING"])
    version = dict(major=1, minor=0)
    send(id=1, method="initialize", params=dict(versions=dict(min=version, max=version),
         required_features=["initialize"], optional_features=[], declarations=binding["declarations"],
         manifest_revision=binding["manifest_revision"]))
    accepted = receive()["result"]
    check(accepted["namespace"] == "manager" and set(accepted["grants"]) == set(binding["grants"]),
          "different Manager binding")
    with socket.socket(socket.AF_UNIX) as channel:
        channel.settimeout(30)
        channel.connect(path)
        with channel.makefile("rb") as stream:
            context = json.loads(stream.readline(16384))
        send(id=2, method="device.connect", params=dict(proof=context["proof"]))
        device = receive()["result"]["device_id"]
        check(device == context["device"], "wrong connector proof")
        channel.sendall(b"ready\n")
    frame = receive()
    params = frame["params"]
    check(frame["method"] == "tool.call" and params["name"] == "terminal_exec"
          and params["arguments"] == dict(command="fixture", device_id=device, principal=context["person"]),
          "wrong Manager dispatch")
    send(id=frame["id"], result=dict(ok=True, data=dict(run_id=context["run"], status="running", pending=True)))
    # Keep the generation alive so the Host can commit the original receipt.
    for _ in sys.stdin.buffer:
        raise AssertionError("unexpected second Manager effect")


@contextmanager
def terminal_model(device):
    calls = []

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(request["model"])
            first = len(calls) == 1
            message = dict(role="assistant", content=None if first else "done")
            if first:
                args = json.dumps(dict(command="fixture", device=device))
                message["tool_calls"] = [dict(id="terminal-origin", type="function",
                                              function=dict(name="run_command", arguments=args))]
            choice = dict(index=0, message=message, finish_reason="tool_calls" if first else "stop")
            data = json.dumps(dict(choices=[choice], usage=dict(prompt_tokens=12, completion_tokens=2))).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port, calls
        finally:
            server.shutdown()
            thread.join()


def terminal_routes(host, upgrade, connector, token, visitor, run):
    path = "/agents/v1/terminals/{run_id}"
    control = path + "/control"
    receipt = path + "/controls/{request_id}"
    params = dict(run_id=run)
    request = dict(request_id=key(), action="cancel")
    lookup = dict(params, request_id=request["request_id"])
    host.http(path, token, params=params, query=dict(cursor="-1"), want=422, problem="validation_error")
    host.http(control, token, dict(request, action="start"), params=params, want=422, problem="validation_error")
    host.http(receipt, token, params=lookup, want=404, problem="not_found")
    record(host, control, error=422, problem="validation_error")
    for route, body, target in [(path, None, params), (control, request, params), (receipt, None, lookup)]:
        host.http(route, body=body, params=target, want=401)
        host.http(route, visitor, body, params=target, want=404)
    with upgrade(host, "/agents/v1/connect", 101, token=connector["token"]) as (send, receive):
        send(dict(type="hello", protocol_version=5, device_id=connector["device_id"], instances=[]))
        send(dict(type="ping"))
        check(json.loads(receive()[1]) == dict(type="pong"), "terminal connector unavailable")
        with ThreadPoolExecutor(max_workers=1) as pool:
            original = None
            for route, action, body, target in [
                (path, "read", None, params), (control, "cancel", request, params),
                (control, "get", request, params), (receipt, "get", None, lookup),
            ]:
                future = pool.submit(host.http, route, token, body, params=target)
                opcode, payload = receive()
                command = json.loads(payload)
                check(opcode == 129 and command["resource"] == "terminal" and command["run_id"] == run
                      and command["action"] == action, "terminal routed to another operation")
                if action == "cancel":
                    original = command["id"]
                elif action == "get":
                    check(command["arguments"]["operation_id"] == original, "cancel replay lost original ID")
                status = "running" if action == "read" else "cancelled"
                send(dict(type="response", id=command["id"],
                          result=dict(run_id=run, output="fixture output", status=status, pending=False)))
                result = future.result(timeout=10)
                check(result["run_id"] == run and result["status"] == status, "wrong terminal response")
                if action == "read":
                    check(result["output"] == "fixture output", "terminal read lost output")
                else:
                    check(result["request_id"] == request["request_id"] and "output" not in result,
                          "wrong terminal control receipt")
        record(host, control, retry="request_id")


def terminal_profile(original, upgrade):
    # This profile has an isolated model and Manager, with no other workers or queued user messages.
    with tempfile.TemporaryDirectory(prefix="term-") as directory, socket.socket(socket.AF_UNIX) as inbox:
        host = Candidate(Path(directory))
        check(host.identity == original.identity, "terminal profile uses another Host")
        person, visitor, run = key(), key(), key()
        with host.running():
            for actor in (person, visitor):
                host.op("person", "create", actor)
            user = host.op("account", "open", "qq", "terminal", "200", "1", "--person", person, "--start", "1")
            bot = host.op("account", "open", "qq", "terminal", "100", "1", "--start", "1")
            connector = host.pair(person, "connector")
            token, other = host.pair(person)["token"], host.pair(visitor)["token"]
        path = str(host.work / "peer.sock")
        inbox.bind(path)
        inbox.listen(1)
        inbox.settimeout(15)
        args = ["-I", "-B", str(Path(__file__).resolve()), "--manager", path]
        with terminal_model(connector["device_id"]) as (port, calls):
            host.config.write_text(host.base + f"""
[main]
endpoint="http://127.0.0.1:{port}/chat/completions"
model="terminal"
name="Yuki"
max_output=128
root_slots=8
max_input_units=4000000
merge_ms=2

[[plugins]]
id="manager"
namespace="manager"
program={json.dumps(sys.executable)}
args={json.dumps(args)}
grants=["tool.call","forget.owner","device.connections"]
[[plugins.tools]]
name="terminal_exec"
description="Isolated Manager fixture"
cacheable=false
parallel_read=false
schema={{type="object"}}
""")
            with host.running():
                with inbox.accept()[0] as peer:
                    peer.settimeout(10)
                    exchange = host.http("/core/v1/entry/exchange", connector["token"],
                                         dict(purpose="connector", plugin="manager"))
                    context = dict(proof=exchange["proof"], device=connector["device_id"], run=run, person=person)
                    peer.sendall(json.dumps(context).encode() + b"\n")
                    with peer.makefile("rb") as response:
                        check(response.readline(16) == b"ready\n", "Manager did not bind device")
                frame = dict(source="terminal-origin", account=user["account"], bot_stage=bot["assignment"],
                             reply_bot="100", kind="message", occurred=100, observed=100,
                             sender=dict(nickname="Fixture"), segments=[dict(type="text", text="fixture")])
                host.op("ingress", "record", json.dumps(frame), "--accept")
                wait(lambda: len(calls) >= 2, "no model turn after Manager dispatch")
                items = host.http("/agents/v1/terminals", token)["items"]
                check(len(items) == 1 and items[0]["run_id"] == run and items[0]["device_id"] == connector["device_id"],
                      "missing original terminal Host receipt")
                terminal_routes(host, upgrade, connector, token, other, run)
                check(calls == ["terminal", "terminal"], "unexpected model requests")
        merge_checks(original, host)
        original.events.extend(dict(event, profile="isolated-terminal") for event in host.events)


if __name__ == "__main__":
    check(len(sys.argv) == 3 and sys.argv[1] == "--manager", "Manager fixture only")
    manager_stdio(sys.argv[2])
