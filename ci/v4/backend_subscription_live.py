"""EXT-042 installed API 10 FeedPoller -> Rust notification -> Main -> loopback QQ."""
import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import runpy
import tomllib
from pathlib import Path
import subprocess
import sys
import threading


async def poll(consumer, worker, folder, person, entry):
    def offline(event, _args):
        if event in {"socket.getaddrinfo", "socket.connect", "subprocess.Popen"}:
            raise RuntimeError("isolated feed only")

    sys.addaudithook(offline)
    sys.path.insert(0, worker)
    from worker import Host, publish, require
    host = Host()
    base = Path(consumer)
    sys.path[:0] = [str(base / "src"), str(base / "plugins/subscription-monitor")]
    from subscription_delivery import FeedHttp, FeedNotifications
    from subscription_monitor.config import load_config
    from subscription_monitor.polling import FeedPoller, STATE_NAMESPACE
    from yuki_plugin_sdk.results import PluginResult
    from yuki_plugin_sdk.models import NotificationPublishReceipt
    from yuki_plugin_sdk.testing import FakePluginContext
    jobs = Path(folder)
    # Only config, SDK storage and feed HTTP are local fixtures. The Rust owner
    # independently enforces the target before accepting every notification.
    ctx = FakePluginContext("subscription-monitor")
    url = "https://feeds.example.org/fixture"
    target = dict(target_type="private", target_id=person, conversation_id=entry)
    await ctx.config.set("subscriptions", [dict(id="news", url=url, targets=[target])])
    config = await load_config(ctx)
    sub, = config.subscriptions
    await ctx.notifications.grant_target(sub.targets[0], bot_user_id="fixture")
    items = [dict(id="old", content_text="baseline")]
    recorded = []

    async def subscriptions():
        return (await load_config(ctx)).subscriptions

    async def request(method, source, *, headers):
        require(method == "GET" and source == url, "wrong feed")
        return PluginResult(data=dict(status_code=200, body=json.dumps(
            dict(version="https://jsonfeed.org/version/1.1", items=items))))

    async def send(notification):
        payload = notification.model_dump(mode="json", exclude_none=True)
        require(payload["ask_agent"] and not payload.get("text") and payload["target"] == target,
                "unexpected monitor notification")
        accepted = host.call("notification.publish", payload)
        replay = host.call("notification.publish", payload)
        require(accepted["agent_turn_enqueued"] and not accepted["delivery_enqueued"]
                and not accepted["deduplicated"] and replay["deduplicated"]
                and accepted["notification_id"] == replay["notification_id"]
                and accepted["agent_execution"] == replay["agent_execution"], "notification replay changed")
        recorded.append(dict(notification=accepted["notification_id"], execution=accepted["agent_execution"],
                             event=accepted["source_event_id"], event_key=notification.event_key))
        return NotificationPublishReceipt(**{k: accepted[k] for k in NotificationPublishReceipt.model_fields})

    ctx.http.request = request
    ctx.http = FeedHttp(ctx.http, subscriptions)
    ctx.notifications.publish = send
    ctx.notifications = FeedNotifications(ctx.notifications, subscriptions, lambda: True)
    poller = FeedPoller(ctx, asyncio.Event())
    await poller.poll(sub.id, config)
    require(not recorded, "baseline must be silent")
    for _ in range(450):
        if (jobs / "online").exists():
            break
        await asyncio.sleep(.1)
    require((jobs / "online").exists(), "missing QQ receiver")
    item = dict(id="new", url="https://feeds.example.org/new", content_text="Release 42",
                date_published="2026-07-01T18:00:00Z")
    items.extend([item, item])
    for _ in range(2):
        state = await ctx.storage.get(STATE_NAMESPACE, sub.id)
        await ctx.storage.set(STATE_NAMESPACE, sub.id, {**state, "next_poll_at": None})
        await poller.poll(sub.id, config)
    require(len(recorded) == 1, "duplicate monitor publication")
    publish(jobs / "publication.json", recorded[0])
    try:
        while True:
            host.receive(180)
    except EOFError:
        return


def gateway(folder):
    from websockets.sync.client import connect
    settings = json.load(sys.stdin)
    headers = {"X-Client-Role": "Universal", "X-Self-ID": "100", "Authorization": "Bearer " + settings["key"]}
    with connect(f"ws://127.0.0.1:{settings['port']}/onebot/100", additional_headers=headers,
                 proxy=None, open_timeout=8, close_timeout=2) as wire:
        (Path(folder) / "online").touch(exist_ok=False)
        frame = json.loads(wire.recv(timeout=30))
        segment, = frame["params"]["message"]
        if (frame["action"] != "send_private_msg" or str(frame["params"]["user_id"]) != "200" or
                segment["type"] != "text" or segment["data"]["text"] != "Release 42"):
            raise RuntimeError("wrong subscription delivery")
        wire.send(json.dumps(dict(echo=frame["echo"], status="ok", retcode=0, data=dict(message_id=5442))))
        # Keep the socket alive until the Host has durably settled the response.
        import time
        import sqlite3
        with sqlite3.connect(Path(settings["db"]).as_uri() + "?mode=ro", uri=True) as db:
            for _ in range(200):
                if db.execute("SELECT 1 FROM notification_publications n JOIN executions x ON x.id=n.agent_execution WHERE x.state='completed'").fetchone():
                    break
                time.sleep(.05)
        print("ack")


if __name__ == "__main__":
    if sys.argv[1] == "--gateway":
        gateway(sys.argv[2])
    elif sys.argv[1] == "--poll":
        asyncio.run(poll(*sys.argv[2:]))
    else:
        raise ValueError("fixture role required")
else:
    from assembled_backend import Candidate, check, key
    from backend_personal_checks import rows, tool, result
    from backend_profiles import wait
    from backend_release import declaration


@contextmanager
def model(page):
    calls = []

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(body)
            message = dict(role="assistant", content="done")
            if len(calls) == 1:
                message.update(content=None, tool_calls=[tool("send", "release42", text="Release 42")])
            elif len(calls) == 3:
                message.update(content=None, tool_calls=[tool("read_webpage", "combined-page", url=page)])
            payload = json.dumps(dict(choices=[dict(message=message,
                finish_reason="tool_calls" if message.get("tool_calls") else "stop")],
                usage=dict(prompt_tokens=120, completion_tokens=8))).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port, calls
        finally:
            server.shutdown()
            thread.join()


def exercise(root, original, gateway_python):
    import language_runner as lr
    from backend_lifecycle import declaration as workflow_plugin, job
    from api10_bundle import UNIT, materialize
    place = lr.formal_place("backend-monitor", root=root, scope=(UNIT,))
    try:
        place.require(("python", "uv"))
        package, requirements, consumer = materialize(root / UNIT, place.work, "EXT-027")
        directory = place.work / "runtime"
        python = lr.env_python(directory)
        place.run(["uv", "venv", "--python", lr.interpreter(place.lock, place), directory], place.work)
        place.run(["uv", "pip", "install", "--python", python, "--only-binary", ":all:",
                   "--require-hashes", "-r", requirements], place.work)
        work = original.work / "subscription"
        work.mkdir(mode=0o700)
        host = Candidate(work)
        check(host.identity == original.identity, "subscription Host differs")
        person = key()
        with host.running():
            host.op("person", "create", person)
            user = host.op("account", "open", "qq", "compact", "200", "1", "--person", person, "--start", "1")
            bot = host.op("account", "open", "qq", "compact", "100", "1", "--start", "1")
            entry = host.op("entry", "private", user["assignment"], bot["assignment"])["entry"]
        host.env["YUKI_SUB_QQ"] = key()
        script = Path(__file__).resolve()
        args = ["-I", "-B", str(script), "--poll", str(consumer),
                str(root / "plugins/memory-maintenance/python"), str(work), person, entry]
        memory = root / "plugins/memory-maintenance"
        spec = tomllib.loads((memory / "plugin-workflow.toml").read_text())
        jobs = work / "memory-state"
        jobs.mkdir(mode=0o700)
        host.env["YUKI_MEMORY_WORKFLOW_JOBS"] = str(jobs)
        case = runpy.run_path(str(root / "tests/cases/EXT-042.py"))
        with model(case["URL"]) as (port, calls), case["fixtures"]() as (proxy, _, pages, _done):
            host.env.update(YUKI_WEB_FETCH_HTTP_PROXY=proxy, YUKI_WEB_FETCH_NO_PROXY="")
            host.config.write_text(host.base + f"""
[main]
endpoint="http://127.0.0.1:{port}/v1/chat/completions"
model="fixture"
name="Yuki"
max_output=256
root_slots=12
max_input_units=1400000
merge_ms=1

[qq]
namespace="compact"
designated_ingress="100"
[[qq.bots]]
self_id="100"
stage="{bot['assignment']}"
token_env="YUKI_SUB_QQ"

[[plugins]]
id="subscription-monitor"
namespace="subscription-monitor"
program={json.dumps(str(python))}
args={json.dumps(args)}
grants=["notification.publish","forget.owner"]
[plugins.notifications]
agent=true
[plugins.notifications.targets]
"{entry}"="{bot['assignment']}"
""" + declaration(original) + workflow_plugin(spec, memory, True, person, entry, port))
            with host.running():
                process = subprocess.run([gateway_python, "-I", "-B", script, "--gateway", work],
                                         cwd=work, capture_output=True, text=True, timeout=45,
                                         input=json.dumps(dict(key=host.env["YUKI_SUB_QQ"], port=host.port, db=str(host.data / "core.sqlite"))),
                                         env=dict(PATH=os.defpath, HOME=str(work), TMPDIR=str(work)))
                check(process.returncode == 0 and process.stdout.strip() == "ack",
                      f"monitor did not reach QQ, model turns={len(calls)}")
                publication = work / "publication.json"
                wait(publication.is_file, "missing publication")
                receipt = json.loads(publication.read_bytes())
                def completed():
                    state = rows(host, "SELECT x.state,t.diagnostic FROM executions x LEFT JOIN main_turns t ON t.execution=x.id WHERE x.id=?", receipt["execution"])
                    check(state and state[0][0] != "held", f"notification unavailable: {state}, turns={len(calls)}")
                    return state[0][0] == "completed"
                wait(completed, f"notification agent never completed, turns={len(calls)}")
                check(len(calls) == 2 and "subscription-monitor" in str(calls[0]["messages"]),
                      "Main lost original subscription context")
                result(calls[1], "release42")
                check(rows(host, "SELECT count(*) FROM social_outbound WHERE namespace=?",
                           receipt["execution"]) == [(1,)], "delivery not committed exactly once")
                check(rows(host, "SELECT id,event FROM notification_publications WHERE plugin='subscription-monitor'")
                      == [(receipt["notification"], receipt["event"])], "wrong authoritative receipt")
                # Verify both other workers in this process without stopping the
                # poller or reinitializing the Rust owner between operations.
                archive = dict(action="archive", rows=[dict(id=1, state="paid")], watermark=receipt["event"])
                check(job(jobs, "archive", archive)["state"] == "archived", "workflow was unavailable")
                frame = dict(source="combined-page", account=user["account"], bot_stage=bot["assignment"],
                             reply_bot="100", occurred=200, observed=200, kind="message",
                             sender=dict(nickname="Alice"), segments=[dict(type="text", text="read the page")])
                source = host.op("ingress", "record", json.dumps(frame), "--accept")["event"]
                wait(lambda: rows(host, "SELECT 1 FROM executions WHERE source=? AND state='completed'", source),
                     "combined reader did not finish")
                check(len(calls) == 4 and pages == [case["TARGET"], [case["TARGET"], "/page"]],
                      "reader in combined profile did not fetch once")
                answer = result(calls[-1], "combined-page")
                item, = answer["sources"]
                check(answer["partial_failure"] is False and item["url"] == case["URL"] and
                      item["relevant_content"] == "Public & original", "combined page result mismatch")
                plugins = host.op("host", "status")["plugins"]
                check(len(plugins) == 3 and all(row["online"] for row in plugins), "a combined worker exited")
                package.update(together=["web-fetch", "memory-workflow", "subscription-monitor"],
                               receipt=receipt, destination="private QQ via isolated gateway", confirmed=1,
                               feed="isolated JSON Feed", context="API 10 local configuration and storage",
                               publication="Rust notification.publish", model="isolated Main response")
        original.events.extend(dict(e, profile="subscription") for e in host.events)
    finally:
        place.reclaim()
    check(not place.escapes() and not place.residue(), "subscription package escaped its controlled workspace")
    return package
