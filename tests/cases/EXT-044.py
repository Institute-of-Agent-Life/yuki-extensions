"""Check the backend side of the desktop handoff, with a fresh database and a cold restart."""
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tomllib

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ci/v4"))
from assembled_backend import Candidate, SOURCE, check, contract, digest, key, receipt, stage
from backend_lifecycle import declaration as workflow_config, job, model
from backend_profiles import connector_session, wait
from backend_release import RELEASE, declaration, install, operator, pair_installed

DESKTOP = ("YUKI_DESK_002", "YUKI_DESK_003")


def save(output, name, value):
    (output / name).write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def desktop(card, *files):
    folder = Path(os.environ["YUKI_" + card.replace("-", "_")])
    manifest = json.loads((folder / "manifest.json").read_bytes())
    check((manifest["card"], manifest["status"], manifest["exit_code"]) == (card, "verified", 0),
          card + " not verified")
    for name in files:
        check(digest(folder / name) == manifest["artifacts"][name], card + " receipt changed")
    return [json.loads((folder / name).read_bytes()) for name in files]


@contextmanager
def work_peer():
    """Only model decisions are fixtures. Rust owns scheduling, state, dispatch and receipts."""
    calls = []

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            tools = {row["function"]["name"] for row in request.get("tools", [])}
            name, args = (("manage_task", {"action": "start", "goal": "handoff receipt"})
                          if not calls else ("wait", {"for": [{"message": True}]}))
            calls.append((name, name in tools))
            tool = dict(id="handoff-" + name, type="function", function=dict(name=name, arguments=json.dumps(args)))
            message = dict(role="assistant", content=None, tool_calls=[tool])
            payload = json.dumps(dict(id="fixture", choices=[dict(index=0, message=message, finish_reason="tool_calls")],
                                      usage=dict(prompt_tokens=5, completion_tokens=1))).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1/chat/completions", calls
        finally:
            server.shutdown()
            thread.join()


def interrupted_work(host, frame, token, recipient, conversation):
    listing = "/client/v1/works"
    work = listing + "/{identity}"
    lookup = "/client/v1/requests/{request_id}"
    with work_peer() as (endpoint, calls):
        host.config.write_text(host.base + f"""
[main]
endpoint="{endpoint}"
model="fixture"
name="Yuki"
max_output=128
root_slots=8
max_input_units=4000000
merge_ms=2
""")
        with host.running(interrupt=True):
            work_input = dict(frame, source="handoff-work", occurred=100, observed=100, reply_bot="100",
                              sender=dict(nickname="Alice"), segments=[dict(type="text", text="start handoff")])
            origin = host.op("ingress", "record", json.dumps(work_input), "--accept")["event"]

            def waiting():
                return [item for item in host.http(listing, token)["works"] if item["state"] == "waiting_user"]

            wait(waiting, "real Work did not reach a waiting state", seconds=40)
            current, = waiting()
            target = dict(identity=current["work_id"])
            check(current["conversation_id"] == conversation and current["goal"] == "handoff receipt",
                  "Work belongs to the wrong source")
            check(calls == [("manage_task", True), ("wait", True)], "unexpected Work dispatch sequence")
            host.http(work, recipient, params=target, want=404, problem="not_found")
            request = dict(request_id=key())
            body = dict(request, expected_revision=current["revision"])
            cancel = work + "/cancel"
            # Keep the response unread until a separate connection sees the durable receipt.
            with closing(HTTPConnection("127.0.0.1", host.port, timeout=10)) as transport:
                transport.request("POST", cancel.format(**target), json.dumps(body),
                                  {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
                wait(lambda: host.http(lookup, token, params=request)["found"], "missing cancel receipt")
                saved = host.http(lookup, token, params=request)
                check(saved["operation_kind"] == "client.work_cancel" and saved["target"] == current["work_id"]
                      and saved["status"] == "succeeded" and saved["result"]["state"] == "cancelled", "wrong cancellation receipt")
    host.config.write_text(host.base)
    with host.running():
        check(host.http(lookup, token, params=request) == saved, "cold start changed the cancellation receipt")
        replay = host.http(cancel, token, body, params=target)
        check(replay == dict(saved["result"], replay=True), "cancel replay produced a new operation")
        check(host.http(lookup, token, params=request) == saved, "replay changed the durable receipt")
        state = host.http(work, token, params=target)
        check(state["state"] == "cancelled" and state["revision"] == replay["revision"],
              "cancellation effect did not survive restart")
        host.http(cancel, token, dict(body, expected_revision=current["revision"] + 1), params=target,
                  want=409, problem="request_conflict")
    return dict(work_id=current["work_id"], event_id=origin, operation_id=request["request_id"],
                operation=saved["operation_kind"], receipt_event=saved["event_id"], revision=state["revision"],
                model="loopback fixture", fault="unread response then forced Host stop", lookup=lookup)


def connected(root, host, package, admin, person, token, other, recipient, conversation, watermark, work):
    """Use the same source event, Host database and Connector candidate for both restarts."""
    source = root / "plugins/memory-maintenance"
    install_dir = host.work / "workflow"
    jobs = host.work / "desktop-jobs"
    jobs.mkdir(mode=0o700)
    hashes = {}
    for name in ("plugin-workflow.toml", "python/worker.py", "python/workflow.py", "python/receipts.py"):
        original, copy = source / name, install_dir / name
        copy.parent.mkdir(parents=True, exist_ok=True)
        check(not original.is_symlink(), "unexpected workflow symlink")
        shutil.copyfile(original, copy)
        hashes[name] = digest(original)
        check(digest(copy) == hashes[name], "workflow installation changed")
    spec = tomllib.loads((install_dir / "plugin-workflow.toml").read_text())
    check(spec["id"] == "memory-workflow" and spec["env"][0] == "YUKI_MEMORY_WORKFLOW_JOBS",
          "unexpected Python service")
    host.env["YUKI_MEMORY_WORKFLOW_JOBS"] = str(jobs)
    target = dict(identity=spec["id"])
    plugin = "/admin/v1/plugins/{identity}"
    access = "/client/v1/computer-access"
    messages = "/client/v1/messages"
    lookup = "/client/v1/requests/{request_id}"
    command = dict(request_id=key(), text="desktop request recovery")
    request = dict(request_id=command["request_id"])
    workflow = dict(action="preview", kind="reflection", job="desktop-" + work["work_id"],
                    scope="own", route="review", events=[work["event_id"]])

    def ready():
        wait(lambda: host.http(plugin, admin, params=target)["status"] == "running", "Python service not ready")
        state = host.http(plugin, admin, params=target)
        check(sorted(state["approved_permissions"]) == sorted(spec["grants"]), "workflow capabilities mismatch")
        return state["manifest_hash"]

    with model(conversation, "start handoff", work["event_id"]) as (port, calls):
        host.config.write_text(host.base + workflow_config(spec, install_dir, True, person, conversation, port))
        with host.running():
            manifest = ready()
            connector = pair_installed(root, host, token, package)
            transport = connector_session(root, host, package, token, connector["device_id"])
            check(transport["online"] and transport["disconnected"], "no live CLI round trip")
            connector["protocol_session"] = transport
            pair_request = dict(request_id=connector["request_id"])
            pair_receipt = host.http(lookup, token, params=pair_request)
            check(pair_receipt["operation_kind"] == "client.link_code"
                  and pair_receipt["result"]["purpose"] == "connector"
                  and "code" not in pair_receipt["result"], "wrong or disclosed pairing receipt")
            grant_body = dict(request_id=key(), device_id=connector["device_id"], grantee_person_id=other,
                              label="desktop handoff", access="receive_files")
            grant = host.http(access, token, grant_body)
            check(host.http(access, recipient)["received"][0]["id"] == grant["id"], "wrong access recipient")
            archive = dict(action="archive", rows=[dict(id=1, state="pending")], watermark=watermark)
            check(job(jobs, "archive", archive)["state"] == "archived", "missing post-upgrade boundary")
            preview = job(jobs, "preview", workflow)
            check(preview["state"] == "preview" and preview["count"] == 1 and preview["request"],
                  "workflow failed to read the original Host event")
            sent = host.http(messages, token, command)
            saved = host.http(lookup, token, params=request)
            check(saved["operation_kind"] == "message" and saved["result"] == sent
                  and saved["event_id"] == sent["event_id"], "wrong message receipt")
            check(host.http(lookup, recipient, params=request) == {"found": False}, "cross-account receipt")
        with host.running():
            check(ready() == manifest, "workflow changed after restart")
            check(host.http(lookup, token, params=pair_request) == pair_receipt, "lost connector receipt")
            check(job(jobs, "replay", workflow) == preview and calls == ["/model"],
                  "cold replay repeated a model effect or returned another receipt")
            check(host.http(lookup, token, params=request) == saved, "lost message receipt")
            check(host.http(messages, token, command) == dict(sent, replay=True), "message duplicated")
            host.http(messages, token, dict(command, text="different"), want=409, problem="request_conflict")
            events = host.http("/client/v1/conversations/{identity}/events", token,
                               params=dict(identity=sent["conversation_id"]))["items"]
            event, = [row for row in events if row["event_id"] == sent["event_id"]]
            check(event["text"] == command["text"], "message not visible at original destination")
            check(host.http(access, token, grant_body) == grant, "grant replay changed")
            host.http(access, token, dict(grant_body, label="different"), want=409)
            received, = host.http(access, recipient)["received"]
            check(received["id"] == grant["id"] and received["state"] == "active", "grant lost at restart")
            revoke = access + "/{identity}/revoke"
            body = dict(request_id=key())
            params = {"identity": grant["id"]}
            revoked = host.http(revoke, token, body, params=params)
            check(revoked["state"] == "revoked" and host.http(revoke, token, body, params=params) == revoked,
                  "revocation replay differs")
            check(host.http(access, recipient)["received"][0]["state"] == "revoked", "recipient still authorized")
            check(host.http(access, token, grant_body) == revoked, "old publish revived a revoked grant")
            check(host.http(lookup, token, params=dict(request_id=work["operation_id"]))["event_id"]
                  == work["receipt_event"], "service restart changed the original Work receipt")
    check(all(digest(install_dir / name) == sha for name, sha in hashes.items()), "workflow package changed")
    return dict(connector=connector, grant_id=grant["id"], grant_request=grant_body["request_id"],
                revoke_request=body["request_id"], grant_lookup="same-device replay and recipient state",
                message=dict(request, event_id=sent["event_id"], conversation_id=sent["conversation_id"]),
                workflow=dict(package=hashes, manifest=manifest, job=workflow["job"], event_id=work["event_id"],
                              request=preview["request"], preview=preview["preview"], model="loopback fixture",
                              calls=len(calls), applied=False))


def recovery_copy(host, token, work, services):
    """Restore only this test's stopped Host database. This exercises same-schema recovery."""
    check(host.port is None, "recovery requires a stopped candidate")
    source = host.data / "core.sqlite"
    before = digest(source)
    with tempfile.TemporaryDirectory(prefix="restore-", dir=host.work) as temp:
        clone = Candidate(Path(temp))
        check(clone.identity == host.identity, "recovery uses another Host")
        destination = clone.data / "core.sqlite"
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as live, \
                closing(sqlite3.connect(destination)) as backup:
            live.backup(backup)
            check(backup.execute("PRAGMA quick_check").fetchall() == [("ok",)], "recovery copy is damaged")
        snapshot = digest(destination)
        migrated = clone.command("migrate")
        check(migrated["schema_version"] == host.identity["schema"], "wrong recovery schema")
        with clone.running():
            lookup = "/client/v1/requests/{request_id}"
            for request, event in ((work["operation_id"], work["receipt_event"]),
                                   (services["message"]["request_id"], services["message"]["event_id"])):
                check(clone.http(lookup, token, params=dict(request_id=request))["event_id"] == event,
                      "original key lost from restored copy")
            grant, = clone.http("/client/v1/computer-access", token)["published"]
            check(grant["id"] == services["grant_id"] and grant["state"] == "revoked",
                  "recovery revived a revoked grant")
    check(digest(source) == before, "recovery changed the source database")
    return dict(scope="same-schema copy only", schema=host.identity["schema"], backup_sha256=snapshot,
                original_keys=["message", "work_cancel"], grant="revoked")


def upkeep(root, host, output):
    """The image's own upkeep on this same Host: nights that nobody started, reviewed or approved."""
    env = {name: value for name, value in os.environ.items() if name != "YUKI_V4_LEASE"}
    subprocess.run([sys.executable, "-B", str(root / "tests/peers/upkeep_runtime.py"), "--host", str(host.binary),
                    "--package", str(root / "plugins/memory-maintenance"), "--out", str(output / "upkeep")],
                   env=env, check=True, timeout=240)
    report = json.loads((output / "upkeep/upkeep.json").read_bytes())
    check(report["host_sha256"] == host.digest and report["nights"] == 4 and not report["real_provider"],
          "wrong upkeep candidate")
    return report


def verify(root, host, output, preparation):
    folder = Path(os.environ["YUKI_EXT_078"])
    bundle = contract(root, folder)
    lock = "desktop-consumer-lock.json"
    export = receipt(folder, "EXT-078", [lock])
    package = install(root, host)
    previous = Path(os.environ["YUKI_EXT_042"])
    transcript = "consumer-transcripts.json"
    producer = receipt(previous, "EXT-042", [transcript], phase="preparation" if preparation else "acceptance")
    prior = json.loads((previous / transcript).read_bytes())
    check(prior["host"] == host.identity and prior["package"] == package and
          prior["bundle_sha256"] == bundle["bundle_sha256"], "backend differs from EXT-042")
    check(preparation or (producer["card_status"] == "PASS" and not prior.get("pending")), "incomplete EXT-042")
    check(producer["source_snapshot_sha256"] == package["release_snapshot"] ==
          os.environ["YUKI_SOURCE_SNAPSHOT_SHA256"], "mixed EXT-042 / 082 / 044 snapshots")
    check(prior["connector_pairing"]["wheel_sha256"] == package["connector_sha256"],
          "previous CLI does not match installed wheel")
    waiting = []
    if os.environ.get(DESKTOP[0]):
        api, routes = desktop("DESK-002", "contract-bundle-consumer-lock.json", "desktop-consumer-route-diff.json")
        check(api["bundle_sha256"] == bundle["bundle_sha256"] and api["source_snapshot"] == export["source_snapshot_sha256"]
              and api["consumer"] == json.loads((folder / lock).read_bytes()) and not routes["differences"],
              "desktop contract mismatch")
    else:
        waiting.append("DESK-002")
    if os.environ.get(DESKTOP[1]):
        pin, manifest, installed = desktop("DESK-003", "connector-source-lock.json", "connector-runtime-manifest.json",
                                           "connector-01014-preserved-journal.json")
        check(pin["version"] == installed["version"] == package["connector_version"] and pin["commit"] == SOURCE
              and manifest["protocol"] == installed["protocol"] == 5 and
              pin["extensions"]["source"] == package["connector"]["lock"] and
              pin["extensions"]["scripts"] == "4e35f4b79305a14770e7dd127e4719f7ac6ee59ea297fe7792ca8121bfc6afa7",
              "desktop connector mismatch")
    else:
        waiting.append("DESK-003")
    admin = operator(host)
    host.base += declaration(host)
    host.config.write_text(host.base)
    person, request = key(), dict(request_id=key())
    sessions = "/client/v1/acp/sessions"
    lookup = "/client/v1/requests/{request_id}"
    def worker_ready():
        until = time.monotonic() + 20
        while True:
            plugin, = host.http("/admin/v1/plugins", admin)
            check(plugin["plugin_id"] == "web-fetch", "wrong worker")
            if plugin["status"] == "running":
                return
            check(time.monotonic() < until, "packaged worker failed to become ready")
            time.sleep(0.15)

    with host.running() as meta:
        check({"works", "memory", "automations"} <= set(meta["capabilities"]), "missing client capability")
        routes = {}
        for row in bundle["surfaces"]:
            if "operation_id" not in row:
                continue
            path = row["path"]
            if path not in routes:
                routes[path] = host.route_support(re.sub(r"\{[^}]+\}", "1", path))
            row["router"] = routes[path]
            check(routes[path]["status"] != 404 and row["method"] in routes[path]["allow"],
                  "missing candidate route: " + row["method"] + " " + path)
        host.http("/admin/v1/plugins", want=401)
        worker_ready()
        host.op("person", "create", person)
        token = host.pair(person)["token"]
        host.http("/admin/v1/plugins", token, want=403, problem="forbidden")
        host.http("/admin/v1/health", admin, want=403, problem="forbidden")
        host.http("/client/v1/me", admin, want=401, problem="unauthenticated")
        other = key()
        host.op("person", "create", other)
        recipient = host.pair(other)["token"]
        human = host.op("account", "open", "qq", "handoff", "200", "1", "--person", person, "--start", "1")
        bot = host.op("account", "open", "qq", "handoff", "100", "1", "--start", "1")
        frame = dict(source="desktop-handoff", account=human["account"], bot_stage=bot["assignment"],
                     kind="message", occurred=10, observed=10, segments=[dict(type="text", text="handoff fixture")])
        ingress = ("ingress", "record", json.dumps(frame))
        event = host.op(*ingress)["event"]
        entry, = [item for item in host.http("/client/v1/home", token)["entries"]
                  if item["binding_id"] == human["assignment"]]
        session = host.http(sessions, token, request)["session_id"]
        before = host.http(lookup, token, params=request)
    with host.running():
        worker_ready()
        check(host.http(lookup, token, params=request) == before and before["operation_kind"] == "client.acp_session_new",
              "original ACP receipt missing after restart")
        check(host.http(sessions, token, request)["session_id"] == session, "new session created during recovery")
        check(host.op(*ingress)["event"] == event, "new event created by ingress replay")
        events = "/client/v1/conversations/{identity}/events"
        room = {"identity": entry["conversation_id"]}
        host.http(events, recipient, params=room, want=404, problem="not_found")
        check([item["event_id"] for item in host.http(events, token, params=room)["items"]].count(event) == 1,
              "original event not recoverable after restart")
        check(session in {row["conversation_id"] for row in host.sync(token)["conversations"]},
              "ACP session lost from the reconnect projection")
    work_receipt = interrupted_work(host, frame, token, recipient, entry["conversation_id"])
    services = connected(root, host, package, admin, person, token, other, recipient,
                         entry["conversation_id"], event, work_receipt)
    connector = services["connector"]
    restored = recovery_copy(host, token, work_receipt, services)
    nights = upkeep(root, host, output)
    save(output, "desktop-wiring-smoke.json", dict(client="HTTP harness", electron="pending", restart="graceful and forced",
         work=work_receipt, restored=restored, upkeep=nights, source_snapshot=producer["source_snapshot_sha256"],
         event_id=event, conversation_id=entry["conversation_id"], input="isolated QQ ingress fixture",
         request_id=request["request_id"], operation=before["operation_kind"], session_id=session, **services))
    for row in bundle["surfaces"]:
        row["backend_http_status"] = [e["status"] for e in host.events
                                      if (e["method"], e["path"]) == (row["method"], row["path"])]
        row["desktop"] = "pending"
        statuses = row["backend_http_status"]
        row["provider"] = ("candidate Host" if any(200 <= status < 300 for status in statuses)
                           else "rejection only" if statuses else "unverified")
        row["backend_case"] = "EXT-044" if row["backend_http_status"] else None
    save(output, "desktop-case-provider-map.json", bundle["surfaces"])
    return dict(package=package, bundle_sha256=bundle["bundle_sha256"], upstream=SOURCE,
                backend_run=producer["run_id"], handoff_ready=False, work=work_receipt, recovery=restored,
                candidate_snapshot=producer["source_snapshot_sha256"],
                fixture_boundaries=["QQ ingress", "loopback Work and reflection model responses"],
                connector_transport=connector["protocol_session"], inherited_pending=prior.get("pending", []),
                contract_sha256={api: digest(folder / (api + "-api.openapi.json")) for api in ("admin", "client")},
                processes={"Host": host.identity, "Python": services["workflow"], "web-fetch": package["worker_sha256"],
                           "connector_cli": connector["wheel_sha256"], "Electron": "pending"},
                pending=waiting + ["Electron and page-level assertions",
                                   "event and Work receipts in Electron", "prior-version upgrade and Electron acknowledgement interruption"])


def run(root, output, *, preparation=False):
    needed = (*RELEASE, "YUKI_EXT_078", "YUKI_EXT_042") + (() if preparation else DESKTOP)
    return stage(root, "EXT-044", "backend-readiness.json", lambda host: verify(root, host, output, preparation),
                 needs=needed, preparation=preparation)


def prepare(root, output):
    return run(root, output, preparation=True)
