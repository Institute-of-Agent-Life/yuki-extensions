"""Exercise isolated backend candidates. Only the model and injected RPC failure are fixtures."""
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import json
import os
import select
import sqlite3
import subprocess
import threading
import time
import tomllib

from assembled_backend import Candidate, check, digest, key
from backend_release import CONNECTOR


def wait(predicate, detail, seconds=20):
    limit = time.monotonic() + seconds
    while not predicate():
        check(time.monotonic() < limit, detail)
        time.sleep(.05)


def connector_session(root, host, package, token, device, *, combinations=None):
    """Start the installed CLI against the endpoint in the CLI's own pairing file."""
    import language_runner as lr
    directory = host.work / "paired-connector"
    unit = root / CONNECTOR
    wheel, = (host.work / CONNECTOR).glob("*.whl")
    check(digest(wheel) == package["connector_sha256"], "connector changed")
    place = lr.formal_place("backend-session", root=root, scope=(CONNECTOR,))
    log = directory / "connector.log"
    check(not log.exists() or not log.stat().st_size, "stale connector diagnostics")
    legacy = host.identity["commit"] in {"b23f56fd98c6d132bb4f2457741a1ffb2b352ed8",
                                         "6aa312060667522f58a67fa1c4436a7d407a5b2a"}
    route = "/agents/v1/devices"
    detail = route + "/{device_id}"
    params = dict(device_id=device)

    def current():
        directory = host.http(route, token)
        check((directory["min_connector_protocol"], directory["connector_protocol"]) == (5, 5),
              "connector protocol mismatch")
        paired, = directory["devices"]
        check(paired["id"] == device and not directory["instances"], "wrong or unexpected native owner")
        return paired

    if not legacy:
        host.http(route, want=401, problem="unauthenticated")
        check(current()["online"] is False, "pairing alone marked the connector online")
    try:
        python = lr.install_env(unit, place.work / "env", place, place.lock, offline=False)
        place.run(["uv", "pip", "install", "--python", python, "--no-deps", "--no-index", wheel], unit)
        cmd = [python, "-I", "-B", "-m", "yuki_agent_connector", "--data-dir", directory, "run"]
        with subprocess.Popen(cmd, cwd=directory, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, env=dict(PATH=os.defpath, HOME=str(directory),
                                                                TMPDIR=str(directory))) as proc:
            try:
                def observation():
                    check(proc.poll() is None, "connector terminated before transport observation")
                    if legacy:
                        return log.exists() and "connector_state disconnected reason=http_404" in log.read_text()
                    return current()["online"] is True

                wait(observation, "missing connector transport result")
                if legacy:
                    result = {"online": False, "reason": "WebSocket endpoint absent (HTTP 404)"}
                else:
                    capabilities = current()["device_capabilities"]
                    check(capabilities["full_access"] is False and capabilities["version"] == package["connector_version"]
                          and capabilities["platform"] == "linux", "unexpected connector installation or permissions")
                    # A directory announcement is insufficient. Ask the installed CLI to answer
                    # a real read-only command and compare it with that same connection's hello.
                    reply = host.http(detail, token, params=params)
                    check(reply["device_id"] == device and reply["full_access"] is False
                          and reply["receive_files"] is True and reply["fetch_files"] is True
                          and reply["platform"] == capabilities["platform"] and reply["tty"] is False,
                          "live connector failed the terminal.status round trip")
                    result = dict(online=True, protocol=5, version=capabilities["version"],
                                  read="terminal.status", full_access=False)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
        if combinations:
            from backend_agent_reconnect import exercise as agent
            from backend_qq_images import exercise as images
            from backend_subscription_live import exercise as subscription
            from concurrent.futures import ThreadPoolExecutor
            # Only isolated runtime checks can overlap. The wheel and Host are
            # immutable. Each scenario owns its data directory and sockets.
            with ThreadPoolExecutor(max_workers=2) as pool:
                jobs = {name: pool.submit(combinations, name, exercise, host, python)
                        for name, exercise in [("images", images), ("delegation", agent)]}
                result.update({name: future.result() for name, future in jobs.items()})
            result["subscription"] = combinations("subscription", subscription, root, host, python)
    finally:
        place.reclaim()
    check(not place.escapes(), "connector session escaped installation")
    if not legacy:
        wait(lambda: current()["online"] is False, "disconnected connector is still online")
        offline = host.http(detail, token, params=params)
        check(offline["device_id"] == device and offline["error"] == "device_offline"
              and offline["executed"] is False, "offline device received a stale success")
        result["disconnected"] = True
    return result


def missing_rpc(host, package, url):
    """Return JSON-RPC method-not-found to the installed worker's actual authorization check."""
    folder = host.work / "web-fetch"
    manifest = folder / "plugin-webpage-read.toml"
    spec = tomllib.loads(manifest.read_text())
    revision = digest(manifest)
    executable = folder / spec["program"]
    check(digest(executable) == package["worker_sha256"], "changed worker")
    binding = dict(namespace=spec["id"], grants=spec["grants"], manifest_revision=revision,
                   declarations=[dict(kind="tool", name="webpage_read", revision=1)])
    env = dict(host.env, YUKI_PLUGIN_BINDING=json.dumps(binding))
    with subprocess.Popen([executable], cwd=folder, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as worker:
        def receive():
            check(select.select([worker.stdout], [], [], 10)[0], "worker RPC timeout")
            return json.loads(worker.stdout.readline())

        def send(**fields):
            worker.stdin.write(json.dumps(dict(jsonrpc="2.0", **fields)).encode() + b"\n")
            worker.stdin.flush()

        try:
            init = receive()
            check(init["method"] == "initialize" and init["params"]["declarations"] == binding["declarations"],
                  "unexpected worker identity")
            methods = [dict(name=m, revision=1) for m in ("initialize", "tool.call", "tool.status")]
            send(id=init["id"], result=dict(version=dict(major=1, minor=0), schema_revision=1,
                 host_schema_revision=2, features=["initialize"], extension_points=[], method_revisions=methods,
                 namespace=spec["id"], grants=spec["grants"], manifest_revision=revision))
            send(id=101, method="tool.call", params=dict(name="webpage_read", handle="refused", operation="refused",
                 revision=revision, parent=None, ordinal=None, arguments=dict(url=url)))
            request = receive()
            check(request["method"] == "tool.status" and request["params"] == {"handle": "refused"},
                  "reader skipped authorization")
            send(id=request["id"], error=dict(code=-32601, message="method_not_found"))
            response = receive()
            check(response["id"] == 101 and response["result"] == {"ok": False, "error": "scope_unavailable"},
                  "reader accepted a missing status RPC")
        finally:
            worker.stdin.close()
            if worker.poll() is None:
                worker.terminate()
    return dict(worker=package["worker_sha256"], injected="tool.status -32601", refused="scope_unavailable")


@contextmanager
def model():
    requests = []
    held, release = threading.Event(), threading.Event()

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            value = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(value)
            stage = len(requests)
            code = 200
            if value["model"] == "head":
                code = 429
                data = {"error": dict(code="credit_balance_exhausted", type="insufficient_quota",
                                      message="fixture quota")}
            else:
                if value["model"] == "hold":
                    held.set()
                    release.wait(30)
                tool = value["model"] == "compact" and stage == 2
                text = {1: "ok", 3: "published checkpoint E42"}.get(stage, "")
                message = dict(role="assistant", content=None if tool else text)
                if tool:
                    message["tool_calls"] = [dict(id="paired", type="function", function=dict(
                        name="read_chat", arguments=json.dumps(dict(query="look here"))))]
                data = dict(id="fixture", choices=[dict(index=0, message=message,
                            finish_reason="tool_calls" if tool else "stop")],
                            usage=dict(prompt_tokens=92000 if tool else 5, completion_tokens=1))
            encoded = json.dumps(data).encode()
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)
            except (ConnectionResetError, BrokenPipeError):
                if not held.is_set():
                    raise

    with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", requests, held
        finally:
            release.set()
            server.shutdown()
            thread.join()


def fallback(host, url):
    lines = ["schema_version=3"]
    for name in ("head", "backup"):
        lines.append(f"""[profiles.{name}]
provider="fixture"
base_url="{url}"
model="{name}"
api_key_env="MODEL_FIXTURE_KEY"
max_retries=0
default_temperature=0.4
default_max_output_tokens=128
thinking_mode="disabled"
capabilities=["tools"]
protocol="chat_completions"
timeout_seconds=10.0""")
    lines.append("[routes]")
    lines.extend(f'{task}="head"' for task in ("chat_agent", "memory_extraction", "memory_self_reflection",
                                               "memory_dream", "plugin_agent_session", "utility_structured"))
    lines.append('[fallbacks]\nchat_agent=["backup"]')
    (host.data / "model_profiles.toml").write_text("\n".join(lines) + "\n")
    secret = host.data / "model_profiles.secrets.json"
    secret.write_text(json.dumps(dict(version=1, keys=dict(MODEL_FIXTURE_KEY="loopback-only"))))
    secret.chmod(0o600)
    host.config.write_text('model_profiles_file="model_profiles.toml"\n' + host.config.read_text())


def fault_profile(original, name):
    work = original.work / ("profile-" + name)
    work.mkdir()
    host = Candidate(work)
    check(host.identity == original.identity, "fault profile uses another Host")
    person = key()

    def record(index, text):
        frame = dict(source="P-" + str(index), account=user["account"], bot_stage=bot["assignment"],
                     reply_bot="100", occurred=index * 100, observed=index * 100, kind="message",
                     sender=dict(nickname="Alice"), segments=[dict(type="text", text=text)])
        return host.op("ingress", "record", json.dumps(frame), "--accept")["event"]

    def rows(sql, *args):
        with closing(sqlite3.connect((host.data / "core.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(sql, args).fetchall()

    def finished(event):
        wait(lambda: rows("SELECT id FROM executions WHERE source=? AND state='completed'", event),
             name + " never completed")

    with host.running():
        host.op("person", "create", person)
        user = host.op("account", "open", "qq", "compact", "200", "1", "--person", person, "--start", "1")
        bot = host.op("account", "open", "qq", "compact", "100", "1", "--start", "1")
        token = host.pair(person)["token"]
    with model() as (url, requests, held):
        host.config.write_text(host.base + f"""
[main]
endpoint="{url}/chat/completions"
model="{name}"
name="Yuki"
max_output=128
root_slots=8
max_input_units=4000000
merge_ms=2
compact_trigger_tokens=90000
""")
        if name == "fallback":
            fallback(host, url)
        with host.running(interrupt=name == "hold"):
            if name == "compact":
                seed = record(1, "approved public source before this activation")
                finished(seed)
                event = record(2, "protected current activation input")
                finished(event)
                check(len(requests) == 4, "unexpected compression requests")
                cut, resumed = requests[2]["messages"], requests[3]["messages"]
                check("[Host 会话上下文压缩要求]" in cut[-1]["content"] and
                      "protected current activation input" not in str(cut) and "look here" not in str(cut),
                      "compression included current or private input")
                check("published checkpoint E42" in str(resumed) and "protected current activation input" in str(resumed)
                      and sum(m.get("tool_call_id") == "paired" for m in resumed) == 1,
                      "continued context lost its checkpoint, current input or receipt")
                check(rows("SELECT count(*) FROM compact_jobs") == [(1,)] and
                      rows("SELECT count(*) FROM model_tool_intents WHERE call_id='paired'") == [(1,)],
                      "compression replayed an effect")
                host.op("privacy", "erase", "fixture-forget", person, json.dumps([seed]))
                check(rows("SELECT source FROM invalidated_sources WHERE source=? AND subject=?", seed, person)
                      == [(seed,)], "forgotten source still valid")
                check(not rows("SELECT 1 FROM owner_erasures WHERE proof IS NULL"), "pending erasure")
            else:
                event = record(1, "original activation")
                if name == "fallback":
                    finished(event)
                    check([r["model"] for r in requests] == ["head", "backup"], "wrong quota fallback")
                else:
                    check(held.wait(15), "interruption missed in-flight model")
        if name == "hold":
            host.config.write_text(host.base)
            with host.running():
                check(record(1, "original activation") == event, "restarted owner duplicated ingress")
                entry, = [item for item in host.http("/client/v1/home", token)["entries"]
                          if item["binding_id"] == user["assignment"]]
                history = host.http("/client/v1/conversations/{identity}/events", token,
                                    params=dict(identity=entry["conversation_id"]))
                check(sum(x["event_id"] == event for x in history["items"]) == 1, "lost interrupted source")
            check(len(requests) == 1, "duplicate in-flight effect")
        original.events.extend(dict(e, profile=name) for e in host.events)
        return dict(event=event, models=[r["model"] for r in requests], interrupted=held.is_set())


def workflow_service(root, original):
    # Install directly from this candidate's pinned sparse snapshot, including the
    # worker, receipts implementation and plugin manifest. Never use a stale
    # process or an EXT-045 report in place of running the Python service.
    from backend_lifecycle import exercise, INPUTS
    from backend_release import operator
    work = original.work / "workflow"
    work.mkdir(mode=0o700)
    host = Candidate(work)
    check(host.identity == original.identity, "workflow uses another Host")
    operator(host)
    path = root / "plugins/memory-maintenance"
    variable = INPUTS[0]
    old = os.environ.get(variable)
    os.environ[variable] = str(path)
    try:
        proof = exercise(host, True)
    finally:
        if old is None:
            os.environ.pop(variable, None)
        else:
            os.environ[variable] = old
    check(proof["loopback_calls"] == 1 and proof["pending_after"] == 0 and
          proof["owner"] == "memory-workflow", "workflow did not settle")
    original.events.extend(dict(e, profile="memory-workflow") for e in host.events)
    return proof


def subscription_package(root, host):
    from api10_bundle import consume
    folder = host.work / "monitor-package"
    folder.mkdir(mode=0o700)
    report = consume(root, folder, "EXT-027")
    consumer = report["consumer"]
    check(len(consumer["accepted_keys"]) == 2 and consumer["revocation_preserved_pending"] and
          consumer["baseline_notifications"] == 0, "subscription package lost notification ownership")
    return dict(package=report["package"], source=report["upstream"], consumer=consumer,
                installed_tests=report["installed_tests"])
