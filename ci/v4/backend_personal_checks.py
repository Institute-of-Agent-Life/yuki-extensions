"""EXT-046. Disposable Rust Host, real HTTP and local scripted model responses."""
from contextlib import closing, contextmanager, ExitStack
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import queue
import socket
import sqlite3
import sys
import threading

from assembled_backend import check, key
from backend_lifecycle import wait


def operation(**body):
    return dict(request_id=key(), **body)


def tool(tool_name, identity, **args):
    return dict(id=identity, type="function", function=dict(name=tool_name, arguments=json.dumps(args)))


def result(request, identity):
    entries = [m for m in request["messages"] if m.get("tool_call_id") == identity]
    check(len(entries) == 1, "expected one real tool result: " + identity)
    return json.loads(entries[0]["content"])


@contextmanager
def scripted(host):
    """Hold a real in-flight turn while exercising personal and operator APIs."""
    inbox = queue.Queue()
    original = host.config.read_bytes()
    marker = "personal-" + key()

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            calls = []
            if marker.encode() in raw:
                response = queue.Queue()
                inbox.put((json.loads(raw), response))
                try:
                    calls = response.get(timeout=30)
                except queue.Empty:
                    self.send_error(504)
                    return
            message = dict(role="assistant", content=None if calls else "received")
            if calls:
                message["tool_calls"] = calls
            payload = json.dumps(dict(choices=[dict(message=message,
                finish_reason="tool_calls" if calls else "stop")],
                usage=dict(prompt_tokens=70, completion_tokens=10))).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except (ConnectionResetError, BrokenPipeError):
                # A cancelled Work may already have closed its HTTP request.
                return

    class Driver:
        reply = None

        def next(self, *calls):
            self.release(*calls)
            try:
                request, self.reply = inbox.get(timeout=20)
            except queue.Empty as error:
                raise AssertionError("personal model request timed out") from error
            return request

        def release(self, *calls):
            if self.reply is not None:
                self.reply.put(calls)
                self.reply = None

    driver = Driver()
    with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as server, ExitStack() as stack:
        listener = stack.enter_context(socket.socket(socket.AF_UNIX))
        path = str(host.work / "isolated-connector.sock")
        listener.bind(path)
        listener.listen(1)
        listener.settimeout(15)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            host.config.write_text(host.base + f"""
[main]
endpoint="http://127.0.0.1:{server.server_port}/v1/chat/completions"
model="personal-fixture"
name="Yuki"
max_output=256
root_slots=8
max_input_units=4000000
merge_ms=2

[[plugins]]
id="connector"
namespace="connector"
program={json.dumps(sys.executable)}
args={json.dumps(["-I", "-B", "-c", _BRIDGE, path])}
grants=["tool.call","forget.owner","device.connections","native.events"]

[[plugins.tools]]
name="agent_control"
description="isolated connector"
cacheable=false
parallel_read=false
schema={{type="object"}}
""")
            with host.running():
                try:
                    peer = stack.enter_context(listener.accept()[0])
                    peer.settimeout(15)
                    stream = stack.enter_context(peer.makefile("rwb"))
                    yield driver, marker, Connector(host, stream)
                finally:
                    driver.release()
        finally:
            server.shutdown()
            thread.join()
            host.config.write_bytes(original)


def rows(host, sql, *args):
    url = (host.data / "core.sqlite").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(url, uri=True)) as db:
        return db.execute(sql, args).fetchall()


def memory(client, token, visitor, event):
    facts = "/client/v1/memory/facts"
    listing = wait(lambda: client(facts, token, query=dict(about="me"))["items"], "missing explicit personal memory")
    fact, = listing
    identity = dict(fact_id=fact["fact_id"])
    detail = facts + "/{fact_id}"
    before = client(detail, token, params=identity)
    check(before["evidence"][0]["event_id"] == event, "memory does not cite the caller's message")
    client(detail, visitor, params=identity, want=404)
    change = operation(action="correct", expected_revision=before["revision"], text="Favorite tea is green.")
    path = detail + "/corrections"
    client(path, visitor, dict(change, request_id=key()), params=identity, want=404)
    client(path, token, change, params=identity)
    check(client(path, token, change, params=identity)["replay"], "memory correction repeated")
    client(path, token, dict(change, request_id=key()), params=identity, want=409)
    after = client(detail, token, params=identity)
    check(after["text"] == change["text"] and after["revision"] != before["revision"], "memory unchanged")


def schedule(client, token, visitor, driver):
    driver.next()
    turn = driver.next(tool("manage_schedule", "reminder", action="create",
                            trigger=dict(type="after", seconds=7200), goal="later reminder", name="personal"))
    result(turn, "reminder")
    route = "/client/v1/automations"
    item, = client(route, token)["items"]
    check(not client(route, visitor)["items"], "schedule visible to a second account")
    target = dict(automation_id=item["automation_id"], action="pause")
    request = operation(expected_revision=item["revision"])
    pause = route + "/{automation_id}/actions/{action}"
    client(pause, visitor, dict(request, request_id=key()), params=target, want=404)
    check(client(pause, token, request, params=target)["state"] == "paused", "pause did not take effect")
    check(client(pause, token, request, params=target)["replay"], "pause replay lost")
    driver.release()


def artifact(host, client, token, visitor, driver, owner, event):
    execution, = rows(host, "SELECT id FROM executions WHERE source=?", event)
    payload = b"immutable personal delivery"
    name = "personal-report.txt"
    source = host.data / "media-inputs" / name
    with source.open("xb") as stream:
        stream.write(payload)
    asset = host.op("media", "snapshot", execution[0], owner, "snapshot-report", name, name, "file")
    source.write_bytes(b"later revision")
    turn = driver.next(tool("send", "deliver", file=dict(artifact_id=asset["artifact_id"], name=name), as_file=True))
    result(turn, "deliver")
    route = "/client/v1/artifacts"
    published, = client(route, token)["items"]
    digest = hashlib.sha256(payload).hexdigest()
    check((published["artifact_id"], published["version"], published["size"]) ==
          (asset["artifact_id"], digest, len(payload)), "delivery did not pin the original artifact")
    item = dict(identity=published["artifact_id"])
    path = route + "/{identity}"
    client(path, visitor, params=item, query=dict(version=digest), want=404)
    client(path, token, params=item, query=dict(version="0" * 64), want=404)
    body, _ = client(path, token, params=item, query=dict(version=digest), binary=True)
    check(body == payload, "artifact route returned the mutable source")


def work(host, client, token, visitor, admin, driver, me, event, device, operator=False):
    driver.next()
    call_id = "operator-start" if operator else "personal-start"
    turn = driver.next(tool("manage_task", call_id, action="start", goal="isolated private handoff"))
    work_id = result(turn, call_id)["work_id"]
    path = "/client/v1/works/{identity}"
    admin_path = "/admin/v1/works/{identity}"
    item = dict(identity=work_id)
    client(path, visitor, params=item, want=404)
    before = client(path, token, params=item)
    check(before["work_id"] == work_id, "incorrect work projection")
    if operator:
        snapshot = client(admin_path, admin, params=item)
        check(snapshot["id"] == work_id and snapshot["actions"]["cancel"], "operator cannot manage live Work")
        trace = client("/admin/v1/traces/{kind}/{identity}", admin, params=dict(kind="work", **item))
        check(trace["items"] and all(row["work_id"] == work_id for row in trace["items"]), "wrong Work trace")
        change = operation(expected_revision=snapshot["revision"])
        action = admin_path + "/{action}"
        params = dict(item, action="cancel")
        response = client(action, admin, change, params=params)
        client(action, admin, dict(change, expected_revision=snapshot["revision"] + 1),
               params=params, want=409, problem="request_conflict")
        check(client(action, admin, change, params=params) == response, "cancel receipt lost after conflict")
        check(response["success"] and response["resource_id"] == work_id and
              response["effective_state"]["status"] == "cancelled", "operator cancellation not applied")
    else:
        move = operation(conversation_id=me["conversation_id"], previous_id=None)
        client(path + "/move", visitor, move, params=item, want=404)
        moved = client(path + "/move", token, move, params=item)
        check(client(path + "/move", token, move, params=item)["replay"], "move receipt missing")
        view = client(path, token, params=item)
        check(view["source"] == before["source"] and view["move"]["id"] == moved["id"] and
              view["result_delivery"]["conversation_id"] == move["conversation_id"], "move rewrote original source")
        artifact(host, client, token, visitor, driver, me["person_id"], event)
        steps = client(path + "/steps", token, params=item)
        check(steps["steps"], "real tool steps missing")
        client(path + "/steps", visitor, params=item, want=404)
        native = dict(operation_id=key())
        request = operation(text="private addition", agent_target=dict(native, device_id=device))
        client(path + "/inputs", visitor, request, params=item, want=404)
        client(path + "/inputs", token, request, params=item)
        check(client(path + "/inputs", token, request, params=item)["replay"], "duplicate work input")
        operation_path = "/agents/v1/operations/{operation_id}"
        client(operation_path, visitor, params=native, want=404)
        detail = client(operation_path, token, params=native)
        check(detail["work_id"] == work_id and detail["operation_id"] == native["operation_id"],
              "agent operation detached from original work")
        current = client(path, token, params=item)
        cancel = operation(expected_revision=current["revision"])
        client(path + "/cancel", token, cancel, params=item)
        check(client(path + "/cancel", token, cancel, params=item)["replay"], "cancel repeated")
    driver.release()
    check(client(path, token, params=item)["state"] == "cancelled", "cancellation missing on Client")
    return work_id


def exercise(root, host, client, token, visitor_token, admin):
    with scripted(host) as (driver, marker, connector):
        me = client("/client/v1/me", token)
        person = me["person_id"]
        device = host.pair(person, "connector")["device_id"]
        user = host.op("account", "open", "qq", "personal-fixture", "200", "1", "--person", person, "--start", "1")
        bot = host.op("account", "open", "qq", "personal-fixture", "100", "1", "--start", "1")

        def record(index, text):
            frame = dict(source=f"personal-{index}", account=user["account"], bot_stage=bot["assignment"],
                         reply_bot="100", occurred=index * 100, observed=index * 100, kind="message",
                         sender=dict(nickname="Alice"), segments=[dict(type="text", text=text)])
            return host.op("ingress", "record", json.dumps(frame), "--accept")["event"]

        memory(client, token, visitor_token, record(1, "/ai memory add Favorite tea is jasmine."))
        scheduled = record(2, marker + " schedule")
        schedule(client, token, visitor_token, driver)
        wait(lambda: rows(host, "SELECT id FROM executions WHERE source=? AND state='completed'", scheduled),
             "schedule did not settle")
        identities = [work(host, client, token, visitor_token, admin, driver, me, record(i, marker + " private task"),
                           device, operator=i == 4) for i in (3, 4)]
        check(len(set(identities)) == 2, "two Work origins collapsed")
        permissions(host, client, token, visitor_token, driver, person,
                    lambda: record(5, marker + " shared task"), connector)
    return dict(model="loopback fixture", work_count=3, memory="corrected", automation="paused",
                sharing="stdio fixture, provider answer and grantee denial", artifact="pinned delivery read",
                pending=[])


# The connector has no native program. It negotiates the same stdio protocol as
# CORE-064, then relays test frames over a private Unix socket. No proof goes
# through files, command-line arguments or captured diagnostics.
_BRIDGE = """
import json, os, select, socket, sys
binding = json.loads(os.environ["YUKI_PLUGIN_BINDING"])
version = dict(major=1, minor=0)
offer = dict(versions=dict(min=version, max=version), required_features=["initialize"],
             optional_features=[], manifest_revision=binding["manifest_revision"],
             declarations=binding["declarations"])
print(json.dumps(dict(jsonrpc="2.0", id=1, method="initialize", params=offer)), flush=True)
init = json.loads(sys.stdin.buffer.readline(65537))["result"]
if init["namespace"] != "connector" or set(init["grants"]) != set(binding["grants"]):
    sys.exit(2)
methods = {row["name"] for row in init["method_revisions"] if row["revision"] == 1}
if not {"tool.call", "device.connect", "native.notify"} <= methods:
    sys.exit(2)
with socket.socket(socket.AF_UNIX) as conn:
    conn.connect(sys.argv[1])
    while True:
        for ready in select.select([0, conn], [], [])[0]:
            if ready == 0:
                data = os.read(0, 65536)
                if not data:
                    sys.exit(0)
                conn.sendall(data)
            else:
                data = conn.recv(65536)
                if not data:
                    sys.exit(0)
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()
"""


class Connector:
    def __init__(self, host, stream):
        self.host = host
        self.stream = stream
        self.serial = 1

    def send(self, **frame):
        self.stream.write(json.dumps(dict(jsonrpc="2.0", **frame)).encode() + b"\n")
        self.stream.flush()

    def receive(self):
        frame = json.loads(self.stream.readline(65537))
        check(frame["jsonrpc"] == "2.0" and "error" not in frame, "connector RPC failed")
        return frame

    def call(self, method, **params):
        self.serial += 1
        self.send(id=self.serial, method=method, params=params)
        reply = self.receive()
        check(reply["id"] == self.serial, "mismatched RPC response")
        return reply["result"]

    def take(self, record, intent):
        frame = self.receive()
        args = frame["params"]["arguments"]
        check(frame["method"] == "tool.call" and frame["params"]["name"] == "agent_control" and
              args["intent"] == intent and args["delegation"] == record, "wrong native control")
        self.send(id=frame["id"], result=dict(ok=True, data=dict(accepted=True)))
        wait(lambda: rows(self.host, "SELECT 1 FROM work_native_controls WHERE key=? AND state='sent'", args["key"]),
             "connector acceptance not recorded")
        return args


def permissions(host, client, token, visitor, driver, owner, start, connector):
    provider = client("/client/v1/me", visitor)["person_id"]
    device = host.pair(provider, "connector")
    proof = host.http("/core/v1/entry/exchange", device["token"],
                      dict(purpose="connector", plugin="connector"))["proof"]
    connected = connector.call("device.connect", proof=proof)
    check(connected["device_id"] == device["device_id"], "wrong device accepted")
    handle = connected["handle"]
    shares = "/client/v1/agent-shares"
    with client.upgrade(host, "/agents/v1/connect", 101, token=device["token"]) as (send, receive):
        send(dict(type="hello", protocol_version=5, device_id=device["device_id"],
                  instances=[dict(id="personal", driver="test", label="personal fixture", capabilities=[])]))
        send(dict(type="ping"))
        op, payload = receive()
        check(op == 129 and json.loads(payload)["type"] == "pong", "missing connector hello")
        instance, = client(shares, visitor)["instances"]
        grant = client(shares, visitor, operation(instance_id=instance["instance_id"],
                                                  grantee_person_id=owner, label="private"))
        start()
        driver.next()
        turn = driver.next(tool("manage_task", "shared-start", action="start", goal="isolated delegation"),
                           tool("start_subtask", "shared-child", goal="isolated question",
                                executor=dict(device=device["device_id"], agent=instance["instance_id"])))
        record = result(turn, "shared-child")["child_id"]
        prompt = connector.take(record, "prompt")["key"]

        def notify(**body):
            receipt = connector.call("native.notify", handle=handle, operation=record, event_key=key(), payload=body)
            check(receipt["accepted"] and not receipt["replay"], "native event not accepted exactly once")

        for provider_answer in (True, False):
            native = key()
            notify(kind="request", control=prompt, permission_id=native, request="permission",
                   tool="fixture", answer_at="yuki_or_user")
            question, = client(shares + "/requests", visitor)["requests"]
            check(question["grant_id"] == grant["id"] and question["operation_id"] == prompt,
                  "question escaped its original grant")
            params = dict(permission_id=question["permission_id"])
            if provider_answer:
                route = shares + "/requests/{permission_id}/answer"
                actor, other = visitor, token
                option = "allow"
            else:
                route = "/client/v1/works/{identity}/native-requests/{permission_id}/answer"
                params["identity"] = record
                actor, other = token, visitor
                option = "deny"
                client(route, actor, operation(option_id="allow"), params=params, want=403)
            request = operation(option_id=option)
            client(route, other, request, params=params, want=404)
            queued = client(route, actor, request, params=params)
            response = connector.take(record, "respond")
            check((response["permission_id"], response["answer"], response["key"]) ==
                  (native, option, queued["operation_id"]), "answer lost original permission or authority")
            replay = client(route, actor, request, params=params)
            check(replay["operation_id"] == response["key"], "answer replay duplicated control")
            notify(kind="control_receipt", control=response["key"], outcome="response_submitted")
            check(not client(shares + "/requests", visitor)["requests"], "answered permission still open")
        notify(kind="turn_end", control=prompt)
        driver.release()
        revoked = client(shares + "/{identity}/revoke", visitor, operation(), params=dict(identity=grant["id"]))
        check(revoked["state"] == "revoked", "isolated share not revoked")
