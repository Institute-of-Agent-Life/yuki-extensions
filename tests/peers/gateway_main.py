"""Run the actual Telegram binary against loopback Bot APIs, including restarts before and after ACK."""
import json
import os
import queue
import subprocess
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


@contextmanager
def bot_process(binary, directory, api, bot, extra=()):
    grants = ["gateway.inbound", "gateway.send", "gateway.recall", *extra]
    binding = dict(namespace=f"tg.bot{bot}", grants=grants, manifest_revision="f"*64, declarations=[])
    proc = subprocess.Popen([binary], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        env=dict(os.environ, YUKI_PLUGIN_BINDING=json.dumps(binding), YUKI_TELEGRAM_BOT_ID=str(bot),
                 YUKI_TELEGRAM_TOKEN=f"{bot}:fixture", YUKI_TELEGRAM_STATE=str(directory),
                 YUKI_TELEGRAM_API=f"http://127.0.0.1:{api.server_port}"))
    messages = queue.Queue()

    def pump():
        for line in proc.stdout:
            messages.put(json.loads(line))
        messages.put(None)

    threading.Thread(target=pump, daemon=True).start()

    def read():
        msg = messages.get(timeout=8)
        assert msg, ("gateway stopped", proc.poll())
        return msg

    def send(**message):
        proc.stdin.write(json.dumps(dict(jsonrpc="2.0", **message)).encode() + b"\n")
        proc.stdin.flush()

    try:
        init = read()
        revisions = ["initialize", *grants, "gateway.plan_send", "gateway.dispatch_part",
                     *["forget.request", "gateway.read_mentions"] * ("forget.owner" in grants)]
        send(id=init["id"], result={**{k:binding[k] for k in ("namespace","grants","manifest_revision")}, "schema_revision": 1, "version": {"major": 1, "minor": 0},
            "features": ["initialize"], "extension_points": [], "host_schema_revision": 2,
            "method_revisions": [{"name": name, "revision": 1} for name in revisions]})
        yield send, read
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=6)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise


def telegram(binary, directory):
    directory.mkdir(parents=True)
    effects = []
    polls = []

    class API(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            bot, method = self.path[1:].split("/")
            identity = int(bot.removeprefix("bot").split(":")[0])
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if method == "getMe":
                data = {"id": identity, "is_bot": True, "username": f"Bot{identity}"}
            elif method == "getUpdates":
                offset = body.get("offset")
                polls.append((identity, offset))
                data = []
                for update, command in [(51, "disable"), (52, "enable")]:
                    if offset is None or update >= offset:
                        data.append({"update_id": update, "message": {
                            "chat": {"id": -17, "type": "supergroup"}, "date": 33,
                            "message_id": update, "from": {"id": 3},
                            "text": f"/ai@Bot{identity} admin group current {command}"}})
                if not data:
                    time.sleep(.05)
            elif method in ("sendMessage", "deleteMessage"):
                assert body["chat_id"] == "-17"
                effects.append((identity, method))
                data = True if method == "deleteMessage" else {"message_id": 61, "chat": {"id": -17}}
            else:
                self.send_error(404)
                return
            payload = json.dumps({"ok": True, "result": data}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except ConnectionError:
                pass

    api = ThreadingHTTPServer(("127.0.0.1", 0), API)
    threading.Thread(target=api.serve_forever, daemon=True).start()

    def connect(bot):
        return bot_process(binary, directory, api, bot)

    def deliver(bot, send, read):
        route = {"bot": str(bot), "chat": "-17"}
        args = {"route": route, "part_ordinal": 0, "part": {"text": "fixture"}}
        for number in (71, 72):
            send(id=number, method="gateway.dispatch_part", params={"handle": "same-part", "arguments": args})
            result = read()
            assert result["result"] == {"state": "confirmed", "locator": "-17:61"}, result
        original = dict(execution="run", operation="part", event_id=81, native_id="-17:61")
        for number in (73, 74):
            send(id=number, method="gateway.recall", params={"handle": str(number),
                 "arguments": {"route": route, "original": original}})
            assert read()["result"] == {"state": "confirmed"}

    try:
        for bot in (101, 102):
            cursor = directory / f"{bot}.offset"
            with connect(bot) as (send, read):
                first = read()
                assert first["params"]["segments"][0]["text"] == "/ai admin group current disable"
                send(id=first["id"], result={"event": 11, "accepted": False})
                second = read()
                assert second["params"]["segments"][0]["text"] == "/ai admin group current enable"
                assert int(cursor.read_text()) == 52
                deliver(bot, send, read)
            with connect(bot) as (send, read):
                assert read() == second
                deliver(bot, send, read)
                send(id=second["id"], result={"event": 12, "accepted": True})
                deadline = time.monotonic() + 5
                while (bot, 53) not in polls:
                    assert time.monotonic() < deadline
                    time.sleep(.05)
                assert int(cursor.read_text()) == 53
        assert effects == [(bot, method) for bot in (101, 102) for method in ("sendMessage", "deleteMessage")]
        return {"effects": effects, "polls": polls, "host": "fixture", "offset": 53}
    finally:
        api.shutdown()
        api.server_close()


def verify(root, output, binaries, units):
    import hashlib
    import sys
    import runpy
    sys.path[:0] = [str(root / "tests/peers"), str(root / "ci")]
    output.mkdir(parents=True, exist_ok=True)
    report = {}
    for unit in units:
        if binaries is None:
            from package import build
            directory = output / unit
            built = build(root, unit, directory)
            report[unit + "_commands"] = [row["exit_code"] for row in built["commands"]]
        else:
            directory = binaries
        binary = (directory / ("yuki-" + unit)).resolve(strict=True)
        report[unit + "_sha256"] = hashlib.sha256(binary.read_bytes()).hexdigest()
        if unit == "telegram":
            from telegram_media_wire import exercise
            report["bot_replay"] = telegram(binary, output / "bot-state")
            media = exercise(binary, output / "telegram-media")
            media.pop("wire")
            report["original_attachments"] = media
        elif unit == "feishu":
            from feishu_media_wire import one, cleanup_without_credentials
            imports = runpy.run_path(str(root / "tests/cases/EXT-005.py"))["fixture_imports"]
            Frame, serve = imports(root, output)
            cleanup_without_credentials(binary)
            for domain in ("feishu", "lark"):
                for kind in ("file", "image"):
                    observed = one(binary, Frame, serve, domain, kind)
                    observed.pop("wire")
                    observed.pop("fixture_requests")
                    report[domain + "_" + kind] = observed
    return report


if __name__ == "__main__":
    import argparse
    from pathlib import Path
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("units", nargs="+", choices=["telegram", "feishu", "participation"])
    options = parser.parse_args()
    summary = verify(Path(__file__).resolve().parents[2], options.out, options.bin, options.units)
    (options.out / "gateway-check.json").write_text(json.dumps(summary, indent=2) + "\n")
