"""EXT-042 optional workers. All platform and inference endpoints are loopback fixtures."""
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
import tomllib

from assembled_backend import Candidate, check, digest, key
from backend_profiles import wait

UNITS = ("telegram", "feishu", "lark", "participation")


def rows(host, query, *args):
    uri = (host.data / "core.sqlite").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        return db.execute(query, args).fetchall()


@contextmanager
def http(handle):
    errors = []

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            try:
                size = int(self.headers["Content-Length"])
                check(0 <= size <= 2_000_000, "unexpected fixture request length")
                data = json.dumps(handle(self.path, json.loads(self.rfile.read(size)))).encode()
            except Exception as exc:
                errors.append(type(exc).__name__)
                self.send_error(400)
                return
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()
    check(not errors, "unexpected optional fixture request")


def plugin(fields):
    return "\n[[plugins]]\n" + "".join(f"{k}={json.dumps(v)}\n" for k, v in fields.items())


def online(host):
    plugins = host.op("host", "status")["plugins"]
    return len(plugins) == 1 and plugins[0]["online"]


def install_gateway(host, spec, binary, domain, identity, sender, namespace, env):
    bot = identity["application"]
    with host.running():
        person = key()
        host.op("person", "create", person)
        host.op("account", "open", domain, namespace, sender, "1", "--person", person, "--start", "1")
        stage = host.op("account", "open", domain, namespace, bot, "1", "--start", "1")["assignment"]
    check(set(env) <= set(spec["env"]), "unapproved gateway variables")
    endpoint = env["YUKI_TELEGRAM_API" if domain == "telegram" else "YUKI_FEISHU_API"]
    check(endpoint.startswith("http://127.0.0.1:") and endpoint.rsplit(":", 1)[1].isdigit(),
          "only loopback gateway endpoints permitted")
    host.env.update(env)
    fields = dict(id=spec["id"], namespace=namespace, platform=domain, program=str(binary),
                  bot_stage=stage, erasure_args=[], grants=spec["grants"], env=sorted(env))
    host.config.write_text(host.base + plugin(fields) + "[plugins.gateway_media]\n" +
                           "".join(f"{k}={json.dumps(v)}\n" for k, v in identity.items()))

    def receipt():
        events = rows(host, """SELECT o.event, o.identity FROM gateway_media_origins o
                  JOIN host_ingress i ON i.event=o.event WHERE o.plugin=? AND o.platform=?
                  AND o.namespace=? AND o.stage=?""", spec["id"], domain, namespace, stage)
        check(len(events) == 1 and json.loads(events[0][1]) == identity,
              "missing, duplicated or misbound gateway event " + domain)
        check(rows(host, "SELECT count(*) FROM host_ingress") == [(1,)], "duplicate gateway ingress")
        return events[0][0]
    return receipt


def telegram(host, spec, binary):
    polls = []
    cursor = host.work / "cursor"

    def native(path, body):
        if path == "/bot101:fixture/getMe":
            return dict(ok=True, result=dict(id=101, is_bot=True, username="OriginBot"))
        check(path == "/bot101:fixture/getUpdates", "unexpected bot method")
        polls.append(body.get("offset"))
        if body.get("offset") is not None:
            check(body["offset"] == 45, "wrong acknowledged offset")
            time.sleep(.1)
            return dict(ok=True, result=[])
        message = {"message_id": 9, "from": {"id": 8}, "date": 1,
                   "chat": {"id": -15, "type": "supergroup"}, "message_thread_id": 7,
                   "document": {"file_id": "origin-file"}}
        return dict(ok=True, result=[dict(update_id=44, message=message)])

    with http(native) as url:
        receipt = install_gateway(host, spec, binary, "telegram", dict(application="101"), "8", "tg.bot101",
                                  dict(YUKI_TELEGRAM_API=url, YUKI_TELEGRAM_BOT_ID="101",
                                       YUKI_TELEGRAM_TOKEN="101:fixture", YUKI_TELEGRAM_STATE=str(cursor)))
        with host.running():
            wait(lambda: 45 in polls, "Telegram cursor not acknowledged")
            event = receipt()
            check(online(host), "Telegram worker exited")
        check((cursor / "101.offset").read_text().strip() == "45", "cursor not durable")
        polls.clear()
        with host.running():
            wait(lambda: bool(polls), "Telegram restart did not poll")
            check(polls[0] == 45 and receipt() == event, "Telegram cold resume lost its offset")
    return dict(event=event, cold_offset=45, fixture="Telegram Bot API")


def feishu(root, host, spec, binary, domain):
    from websockets.sync.server import serve
    peers = root / "tests/peers"
    pin = json.loads((peers / "lark-fixture.lock.json").read_bytes())
    check(digest(peers / "lark_frames.py") == pin["schema_sha256"], "changed pbbp2 schema")
    sys.path.insert(0, str(peers))
    try:
        from lark_frames import Frame
    finally:
        sys.path.pop(0)
    app, tenant = "cli_" + domain, "tenant-" + domain
    ack, stop = threading.Event(), threading.Event()
    errors = []

    def socket(conn):
        try:
            check(conn.request.path == "/socket?service_id=9", "unexpected websocket URL")
            ping = Frame.FromString(conn.recv(timeout=10))
            check(any(h.key == "type" and h.value == "ping" for h in ping.headers), "missing ping")
            message = dict(message_id="om_original", chat_id="oc_room", chat_type="group",
                           thread_id="topic", create_time="1000", message_type="file",
                           content=json.dumps({"file_key": "fixture-object"}))
            body = dict(header=dict(app_id=app, tenant_key=tenant, event_type="im.message.receive_v1"),
                        event=dict(sender=dict(sender_type="user", sender_id=dict(open_id="ou_user")),
                                   message=message))
            event = Frame(SeqID=17, LogID=81, service=9, method=1, payload=json.dumps(body).encode())
            for name, value in dict(type="event", message_id="17", sum="1", seq="0").items():
                event.headers.add(key=name, value=value)
            conn.send(event.SerializeToString())
            reply = Frame.FromString(conn.recv(timeout=12))
            check((reply.SeqID, reply.LogID, json.loads(reply.payload)) == (17, 81, {"code": 200}),
                  "Feishu ack mismatch")
            ack.set()
            stop.wait(70)
        except Exception as exc:
            errors.append(type(exc).__name__)

    def native(path, body):
        check(path == "/callback/ws/endpoint" and body == {"AppID": app, "AppSecret": "fixture-" + app},
              "wrong Feishu credentials or path")
        return dict(code=0, data=dict(URL=f"ws://127.0.0.1:{ws.socket.getsockname()[1]}/socket?service_id=9",
                                     ClientConfig=dict(PingInterval=30, ReconnectInterval=1,
                                                       ReconnectCount=2, ReconnectNonce=0)))

    with serve(socket, "127.0.0.1", 0, ping_interval=None) as ws, http(native) as url:
        thread = threading.Thread(target=ws.serve_forever, daemon=True)
        thread.start()
        try:
            receipt = install_gateway(host, spec, binary, domain, dict(application=app, tenant=tenant),
                                      "ou_user", "fs." + domain,
                                      dict(YUKI_FEISHU_DOMAIN=domain, YUKI_FEISHU_APP_ID=app,
                                           YUKI_FEISHU_TENANT=tenant, YUKI_FEISHU_APP_SECRET="fixture-" + app,
                                           YUKI_FEISHU_API=url))
            events = []
            for _ in range(2):
                ack.clear()
                with host.running():
                    check(ack.wait(25), domain + " missing native acknowledgement")
                    events.append(receipt())
                    check(online(host), domain + " worker exited")
            check(events[0] == events[1] and not errors, domain + " duplicate after restart")
        finally:
            stop.set()
            ws.shutdown()
            thread.join(5)
    return dict(event=events[0], acknowledged_twice=True, fixture=domain + " REST and pbbp2 websocket")


def participation(root, host, spec, binary, directory):
    space = '["qq","review-fixture","753"]'
    with host.running():
        entry = host.op("entry", "group", space)["entry"]
        person = key()
        host.op("person", "create", person)
        author = host.op("account", "open", "qq", "review-fixture", "200", "1",
                         "--person", person, "--start", "1")
        bot = host.op("account", "open", "qq", "review-fixture", "100", "1", "--start", "1")
    reviewed, main = [], []

    def model(path, request):
        if path == "/main":
            main.append(request["model"])
            return dict(choices=[dict(message=dict(role="assistant", content="ack"), finish_reason="stop")])
        check(path == "/systemone" and request["model"] == "jev-request-fixture", "wrong review route")
        focus = request["state"]["focus"]["text"]
        reviewed.append(focus)
        choices = (dict(floor_state="yuki", interaction_mark="invite_yuki")
                   if "ordinary continuation" in focus else {})
        answers = {}
        for name, question in request["questions"].items():
            value = choices.get(name, "unknown")
            answers[name] = dict(type="choice", choice=value,
                                 probabilities={k: float(k == value) for k in question["criteria"]})
        return dict(model="jev-response-fixture", answers=answers, usage=dict(input_tokens=17, output_tokens=3))

    bridge = root / "plugins/participation/semantic_bridge.py"
    library = directory / "semantic.tar.gz"
    check(digest(library) == "0e2cad3ad0f16e710e39f6fd2c9513c0a4c889ca54617ad6fdcb599f313a6ab4",
          "unexpected semantic library")
    checkpoint = host.work / "review.sqlite"
    receiver = bot["assignment"]
    args = [entry, receiver, "--review", str(directory / "venv/bin/python"), str(bridge), str(library),
            str(checkpoint), "jev", "jev-response-fixture", "Yuki", "--owner", "semantic"]
    grants = [*spec["grants"], "participation.feedback", "participation.sources",
              "participation.self_propose", "llm.complete", "llm.result"]
    fields = dict(id=spec["id"], namespace="participation", program=str(binary), args=args,
                  erasure_args=args, grants=grants)
    host.env["YUKI_REVIEW_FIXTURE"] = key()
    with http(model) as base:
        host.config.write_text(host.base + f"""
[main]
endpoint="{base}/main"
model="main-review-fixture"
name="Yuki"
merge_ms=0
root_slots=3
max_input_units=200000
max_output=128
[qq]
namespace="review-fixture"
designated_ingress="100"
[qq.groups]
"753"="observe"
[[qq.bots]]
self_id="100"
stage="{receiver}"
token_env="YUKI_REVIEW_FIXTURE"
""" + plugin(fields) + f"""
[plugins.participation]
entries=["{entry}"]
[plugins.participation.self_scenes]
"{entry}"="{receiver}"
[plugins.aux_routes.jev]
purposes=["review"]
origins=["event"]
entries=["{entry}"]
[plugins.aux_routes.jev.profile]
endpoint="{base}/systemone"
model="jev-request-fixture"
name="Jev"
merge_ms=0
root_slots=2
max_input_units=200000
max_output=128
key_env="YUKI_REVIEW_FIXTURE"
[plugins.aux_routes.jev.jev]
response_model="jev-response-fixture"
timeout_seconds=14.0
""")

        def packet(native, text, reply=False):
            segments = [dict(type="text", text=text)]
            if reply:
                segments.append(dict(type="reply", native_id="75301"))
            now = time.time_ns() // 1_000_000
            return json.dumps(dict(source=native, native_id=native, account=author["account"],
                                   bot_stage=receiver, reply_bot="100", space=space, kind="message",
                                   observed=now, occurred=now, segments=segments))

        def ingress(body):
            return host.op("ingress", "record", body)["event"]

        def promoted(event):
            return rows(host, "SELECT event FROM participation_promotions WHERE plugin=? AND event=?",
                        spec["id"], event)

        with host.running():
            wait(lambda: online(host), "semantic worker not ready")
            ingress(packet("75301", "review anchor"))
            literal = ingress(packet("75302", "literal-name Yuki", True))
            wait(lambda: any("literal-name" in text for text in reviewed), "literal name was never reviewed")
            original = packet("75304", "ordinary continuation", True)
            event = ingress(original)
            wait(lambda: promoted(event) and main, "review did not activate Main", seconds=40)
            check(any("ordinary continuation" in text for text in reviewed), "missing semantic decision")
            check(checkpoint.exists(), "no private semantic checkpoint")
        with host.running():
            wait(lambda: online(host), "semantic worker failed after restart")
            check(ingress(original) == event, "semantic replay replaced original event")
            check(promoted(event) == [(event,)] and not promoted(literal), "extra semantic promotion")
            check(rows(host, "SELECT event FROM main_inputs WHERE event IN (?,?)", event, literal) == [(event,)],
                  "unexpected Main input after semantic replay")
    check(main == ["main-review-fixture"], "review triggered multiple Main requests")
    return dict(event=event, semantic_only=True, negative="literal name", cold_replay=True,
                library=digest(library), bridge=digest(bridge), fixture="QQ ingress and loopback Jev/Main")


def exercise(root, original, domain):
    check(domain in UNITS, "unknown optional worker")
    directory = Path(os.environ["YUKI_OPTIONAL_WORKERS"])
    manifest = json.loads((directory / "inputs.json").read_bytes())
    check(manifest["host"] == original.digest and manifest["lock"] == digest(root / "Cargo.lock")
          and manifest["snapshot"] == os.environ["YUKI_SOURCE_SNAPSHOT_SHA256"], "mixed optional worker build")
    unit = "feishu" if domain == "lark" else domain
    binary = directory / ("yuki-" + unit)
    declaration = root / "plugins" / unit / "plugin.toml"
    spec = tomllib.loads(declaration.read_text())
    check(spec["id"] == unit and spec["program"] == binary.name and not binary.is_symlink()
          and digest(binary) == manifest["binaries"][unit], "optional worker identity mismatch")
    work = original.work / ("optional-" + domain)
    work.mkdir(mode=0o700)
    host = Candidate(work)
    check(host.identity == original.identity, "different optional Host")
    try:
        if domain == "telegram":
            result = telegram(host, spec, binary)
        elif domain == "participation":
            result = participation(root, host, spec, binary, directory)
        else:
            deps = directory / "venv/lib" / f"python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
            check(deps.is_dir(), "missing locked websocket dependencies")
            sys.path.insert(0, str(deps))
            try:
                result = feishu(root, host, spec, binary, domain)
            finally:
                sys.path.pop(0)
        check(digest(binary) == manifest["binaries"][unit], "worker changed during run")
        return dict(result, build=manifest, declaration=digest(declaration), worker=unit,
                    source="same snapshot, separately built optional worker")
    finally:
        original.events.extend(dict(event, profile=domain) for event in host.events)
