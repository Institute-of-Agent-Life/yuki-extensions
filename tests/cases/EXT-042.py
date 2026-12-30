"""Run the installed worker through the Rust owner. The QQ frame, model and page are fixtures."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import sys
from threading import Event, Thread
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ci/v4"))
from assembled_backend import check, contract, digest, key, stage
from backend_profiles import connector_session, fault_profile, missing_rpc, subscription_package, workflow_service
from backend_release import declaration, install, pair_installed, RELEASE

TARGET = "93.184.216.34:8100"
URL = "http://" + TARGET + "/page"


@contextmanager
def fixtures():
    calls, pages, complete = [], [], Event()

    class Local(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def send(self, mime, data):
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_CONNECT(self):
            if self.path != TARGET:
                self.send_error(403)
                return
            pages.append(self.path)
            self.send_response(200, "Connection established")
            self.end_headers()
            self.close_connection = False

        def do_GET(self):
            pages.append([self.headers["Host"], self.path])
            self.send("text/html", b"<html><style>hidden</style><p>Public &amp; original</p></html>")

        def do_POST(self):
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            calls.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            first = len(calls) == 1
            message = {"role": "assistant", "content": None if first else "complete"}
            if first:
                message["tool_calls"] = [dict(id="page-1", type="function", function={
                    "name": "read_webpage", "arguments": json.dumps({"url": URL})})]
            reply = dict(id="fixture", choices=[dict(index=0, message=message,
                         finish_reason="tool_calls" if first else "stop")],
                         usage=dict(prompt_tokens=2, completion_tokens=1, total_tokens=3))
            self.send("application/json", json.dumps(reply).encode())
            if not first:
                complete.set()

    with ThreadingHTTPServer(("127.0.0.1", 0), Local) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls, pages, complete
        finally:
            server.shutdown()
            thread.join()


def verify(root, host, output):
    bundle = contract(root, Path(os.environ["YUKI_EXT_078"]))
    package = install(root, host)
    # These files travel from the exact Host commit in the same CI archive.
    # Record source identity separately from the independently run worker proofs.
    sdk = root.parent / "host/sdk"
    pinned = {}
    for path in ("rust/Cargo.toml", "rust/Cargo.lock", "rust/src/lib.rs", "python/pyproject.toml",
                 "python/yuki_plugin_sdk/connection.py", "python/yuki_plugin_sdk/host-preview.json"):
        check((sdk / path).is_file() and not (sdk / path).is_symlink(), "missing Host SDK source " + path)
        pinned[path] = digest(sdk / path)
    schema = json.loads((Path(os.environ["YUKI_EXT_082"]) / "polyglot-release-schema.json").read_bytes())
    static = {name: value for name, value in schema["sha256"].items()
              if name.startswith(("deployment/", "handbook/"))}
    check(static and "deployment/default.env.example" in static, "release resources missing")
    failures = []

    def record(name, run, *args):
        # A failed combination must not erase successful siblings or become a
        # successful preparation. Never serialize exceptions, tokens or config.
        proof = dict(host=host.identity, package=package["package_sha256"], bundle=bundle["bundle_sha256"])
        try:
            result = run(*args)
        except (AssertionError, ValueError, TimeoutError, KeyError) as error:
            error.add_note("EXT-042 combination: " + name)
            failures.append(error)
            proof.update(status="FAIL", error_type=type(error).__name__)
            result = None
        else:
            proof.update(status="PASS", result=result)
        with (output / ("profile-" + name + ".json")).open("x") as stream:
            json.dump(proof, stream, sort_keys=True, ensure_ascii=False)
        return result

    person = key()
    with host.running():
        host.op("person", "create", person)
        human = host.op("account", "open", "qq", "compact", "200", "1", "--person", person, "--start", "1")
        bot = host.op("account", "open", "qq", "compact", "100", "1", "--start", "1")
        token = host.pair(person)["token"]
        host.http("/client/v1/me", token)
        connector = pair_installed(root, host, token, package)
        connector["protocol_session"] = connector_session(
            root, host, package, token, connector["device_id"], combinations=record)
        check(not host.op("host", "status")["plugins"], "minimal profile unexpectedly loaded a worker")
    with fixtures() as (endpoint, calls, pages, complete):
        host.env.update(YUKI_WEB_FETCH_HTTP_PROXY=endpoint, YUKI_WEB_FETCH_NO_PROXY="")
        refusal = missing_rpc(host, package, URL)
        check(not pages, "reader fetched before authorization")
        main = f"""
[main]
endpoint="{endpoint}/v1/chat/completions"
model="fixture"
name="Yuki"
max_output=128
root_slots=8
max_input_units=4000000
merge_ms=2
"""
        host.config.write_text(host.base + main + declaration(host))
        with host.running():
            host.http("/client/v1/me", token)
            until = time.monotonic() + 20
            while not any(row["online"] for row in host.op("host", "status")["plugins"]):
                check(time.monotonic() < until, "packaged worker unavailable")
                time.sleep(0.15)
            frame = dict(source="P-1", account=human["account"], bot_stage=bot["assignment"],
                         reply_bot="100", occurred=100, observed=100, kind="message",
                         sender=dict(nickname="Alice"), segments=[dict(type="text", text="read the page")])
            command = ("ingress", "record", json.dumps(frame), "--accept")
            event = host.op(*command)["event"]
            check(complete.wait(40), "no tool continuation")
            check(host.op(*command)["event"] == event, "ingress duplicated")
            home = host.http("/client/v1/home", token)
            entry, = [item for item in home["entries"] if item["binding_id"] == human["assignment"]]
            conversation = entry["conversation_id"]
            params = {"identity": conversation}
            path = "/client/v1/conversations/{identity}/events"
            check([item["event_id"] for item in host.http(path, token, params=params)["items"]].count(event) == 1,
                  "QQ event not recoverable exactly once from the original account")
        with host.running():
            check([item["event_id"] for item in host.http(path, token, params=params)["items"]].count(event) == 1,
                  "QQ event lost or duplicated after reconnect")
            check(any(item["id"] == connector["device_id"]
                      for item in host.http("/client/v1/computer-access", token)["computers"]),
                  "paired connector missing after restart")
            check(any(item["conversation_id"] == conversation and item["latest_event_id"] >= event
                      for item in host.sync(token)["conversations"]), "SSE reconnect lost the QQ event")
    check(len(calls) == 2, "unexpected model turns")
    tools = {tool["function"]["name"] for tool in calls[0]["tools"]}
    check("read_webpage" in tools and not {"webpage_read", "tavily_search"}.intersection(tools), "wrong model capabilities")
    result, = [json.loads(m["content"]) for m in calls[1]["messages"] if m.get("tool_call_id") == "page-1"]
    check(result.get("partial_failure") is False and len(result.get("sources", [])) == 1,
          "missing public page result: " + str(sorted(result)))
    source, = result["sources"]
    check(source["url"] == URL and source["relevant_content"] == "Public & original",
          "real worker result missing")
    check(pages == [TARGET, [TARGET, "/page"]], "missing or repeated page request")
    host.config.write_text(host.base)
    with host.running():
        visitor = key()
        host.op("person", "create", visitor)
        verify_file = runpy.run_path(str(root / "tests/cases/EXT-046.py"))["attachment"]
        verify_after_restart = verify_file(host.http, token, host.pair(visitor)["token"],
                                           host.http("/client/v1/me", token)["conversation_id"])
    with host.running():
        verify_after_restart()
    faults = {name: record(name, fault_profile, host, name) for name in ("compact", "fallback", "hold")}
    workflow = record("workflow", workflow_service, root, host)
    monitor = record("monitor-package", subscription_package, root, host)
    from backend_optional_workers import UNITS, exercise as optional_worker
    optional = {name: record(name, optional_worker, root, host, name) for name in UNITS}
    if failures:
        raise ExceptionGroup("EXT-042 failed combinations", failures)
    session = connector["protocol_session"]
    check(monitor["package"] == session["subscription"]["package"], "monitor package changed between profiles")
    pending = ["full optional plugin set on one candidate",
               "native external program beyond the deterministic protocol peer"]
    if not session["online"]:
        pending.append("connector protocol 5 session")
    return dict(package=package, sdk_sources=pinned, static_resources=static,
                bundle_sha256=bundle["bundle_sha256"], event=event,
                conversation=conversation, connector_pairing=connector, reconnect="HTTP and SSE after cold restart",
                profiles={"minimal": ["pair", "me", "no plugin"],
                          "common": dict(reader="read_webpage", connector=session.get("read"),
                                         images=session["images"], delegation=session["delegation"]),
                          "lexical-only": dict(memory_workflow=workflow, ingress="QQ replay and model continuation"),
                          "subscription": dict(offline=monitor, live=session["subscription"]),
                          "optional": optional,
                          "full": dict(verified_together=session["subscription"]["together"],
                                       pending="remaining upstream optional services")},
                enabled_tools=sorted(tools),
                faults=faults, missing_rpc=refusal,
                attachment=dict(inbound="HTTP upload, recipient isolation, replay, hash and restart",
                                outbound=session["delegation"]["authorized_file_work"]),
                fixtures=["QQ OneBot peer", "model response", "HTTP origin through loopback proxy",
                          "tool.status failure", "native stdio peer", "subscription SDK storage and feed HTTP"],
                pending=pending)


def run(root, output, *, preparation=False):
    return stage(root, "EXT-042", "consumer-transcripts.json", lambda host: verify(root, host, output),
                 needs=(*RELEASE, "YUKI_EXT_078", "YUKI_OPTIONAL_WORKERS"), preparation=preparation)


def prepare(root, output):
    return run(root, output, preparation=True)
