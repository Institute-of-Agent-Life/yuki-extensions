"""QQ private media round-trip using a loopback OneBot peer and the actual Rust owner."""
import base64
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading
import zlib


def image(rgb):
    def chunk(kind, value):
        return (struct.pack(">I", len(value)) + kind + value +
                struct.pack(">I", zlib.crc32(kind + value) & 0xffffffff))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)) +
            chunk(b"IDAT", zlib.compress(bytes([0, *rgb]))) + chunk(b"IEND", b""))


PICTURES = [image((240, 32, 31)), image((47, 32, 224))]
ENCODED = [base64.b64encode(p).decode() for p in PICTURES]
HASHES = [hashlib.sha256(p).hexdigest() for p in PICTURES]


def gateway():
    from websockets.sync.client import connect
    settings = json.load(sys.stdin)
    headers = {"X-Client-Role": "Universal", "X-Self-ID": "100", "Authorization": "Bearer " + settings["key"]}
    with connect(f"ws://127.0.0.1:{settings['port']}/onebot/100", additional_headers=headers,
                 proxy=None, open_timeout=8, close_timeout=2) as wire:
        packet = dict(self_id=100, user_id=200, post_type="message", message_type="private", sub_type="friend",
                      message_id=502, time=100, message=[dict(type="text", data=dict(text="reply to each photo")),
                        *[dict(type="image", data=dict(file=f"photo-{n}")) for n in range(2)]])
        wire.send(json.dumps(packet))
        sent = []
        for n, encoded in enumerate(ENCODED):
            lookup = json.loads(wire.recv(timeout=15))
            if lookup["action"] != "get_image" or lookup["params"] != {"file": f"photo-{n}"}:
                raise RuntimeError("wrong original attachment")
            wire.send(json.dumps(dict(echo=lookup["echo"], status="ok", retcode=0, data=dict(base64=encoded))))
            reply = json.loads(wire.recv(timeout=15))
            segment, = reply["params"]["message"]
            if (reply["action"] != "send_private_msg" or str(reply["params"]["user_id"]) != "200" or
                    segment["type"] != "image" or segment["data"]["file"] != "base64://" + encoded):
                raise RuntimeError("unexpected recipient or image")
            sent.append(5200 + n)
            wire.send(json.dumps(dict(echo=reply["echo"], status="ok", retcode=0, data=dict(message_id=sent[-1]))))
        print(json.dumps(sent))


if __name__ == "__main__":
    gateway()
else:
    from assembled_backend import Candidate, check, key
    from backend_personal_checks import rows, tool, result
    from backend_profiles import wait


@contextmanager
def interactive(host, person):
    turns, failures = [], []

    def respond(index, request):
        (source, execution), = rows(host, "SELECT e.event_id,x.id FROM event_locators e "
                                    "JOIN executions x ON x.source=e.event_id WHERE e.native_id='502'")
        n, viewed = divmod(index, 2)
        if not viewed:
            if n:
                result(request, "send-" + str(n - 1))
            if n == len(PICTURES):
                return []
            return [tool("view_file", f"view-{n}", event_id=source, attachment=n, question="inspect the photo")]
        receipt = result(request, f"view-{n}")
        check(receipt["state"] == "native_image" and receipt["sha256"] == HASHES[n], "wrong image receipt")
        images = [part["image_url"]["url"] for message in request["messages"]
                  if isinstance(message.get("content"), list) for part in message["content"]
                  if part.get("type") == "image_url"]
        check(images and images[-1] == "data:image/png;base64," + ENCODED[n], "wrong visual continuation")
        version = host.op("media", "pin", execution, person, str(source), str(n), f"pin-{n}", f"photo-{n}.png", "image")
        check(version["sha256"] == HASHES[n], "original attachment changed")
        return [tool("send", f"send-{n}", file=dict(artifact_id=version["artifact_id"]))]

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            try:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls = respond(len(turns), body)
                turns.append([item["function"]["name"] for item in calls])
                message = dict(role="assistant", content=None if calls else "done")
                if calls:
                    message["tool_calls"] = calls
                payload = json.dumps(dict(choices=[dict(message=message,
                    finish_reason="tool_calls" if calls else "stop")],
                    usage=dict(prompt_tokens=120, completion_tokens=10))).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except Exception as exc:
                failures.append(exc)
                self.send_error(500)

    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port, turns, failures
        finally:
            server.shutdown()
            thread.join()


def exercise(original, python):
    work = original.work / "qq-images"
    work.mkdir(mode=0o700)
    host = Candidate(work)
    check(host.identity == original.identity, "QQ Host changed")
    person = key()
    with host.running():
        host.op("person", "create", person)
        host.op("account", "open", "qq", "compact", "200", "1", "--person", person, "--start", "1")
        bot = host.op("account", "open", "qq", "compact", "100", "1", "--start", "1")
    host.env["YUKI_MEDIA_FIXTURE"] = key()
    with interactive(host, person) as (port, turns, failures):
        host.config.write_text(host.base + f"""
[media]
gateway_transfer_directory={json.dumps(str(host.data / "media-transfer"))}

[main]
endpoint="http://127.0.0.1:{port}/v1/chat/completions"
model="fixture"
name="Yuki"
max_output=256
root_slots=12
max_input_units=1400000
merge_ms=1
vision_input=true

[qq]
namespace="compact"
designated_ingress="100"

[[qq.bots]]
self_id="100"
stage="{bot['assignment']}"
token_env="YUKI_MEDIA_FIXTURE"
""")
        with host.running():
            process = subprocess.run([python, "-I", "-B", Path(__file__).resolve()], cwd=work, capture_output=True,
                                     input=json.dumps(dict(port=host.port, key=host.env["YUKI_MEDIA_FIXTURE"])),
                                     env=dict(PATH=os.defpath, HOME=str(work), TMPDIR=str(work)), text=True, timeout=70)
            if failures:
                raise failures[0]
            check(process.returncode == 0, f"QQ media gateway failed at turn {len(turns)}")
            check(json.loads(process.stdout) == [5200, 5201], "wrong QQ message IDs")
            wait(lambda: rows(host, "SELECT x.id FROM executions x JOIN event_locators e ON e.event_id=x.source "
                                    "WHERE e.native_id='502' AND x.state='completed'"), "media activation unfinished")
            check(turns == [["view_file"], ["send"], ["view_file"], ["send"], []], "unexpected media dispatch")
            receipts = rows(host, "SELECT p.child,p.state,v.digest FROM social_part_receipts p "
                                  "JOIN social_part_versions r USING(namespace,child) JOIN media_versions v ON v.id=r.version "
                                  "ORDER BY p.rowid")
            check([r[1:] for r in receipts] == [("confirmed", value) for value in HASHES] and
                  len({r[0] for r in receipts}) == 2, "pictures lack independent final receipts")
    original.events.extend(dict(e, profile="qq-images") for e in host.events)
    return dict(gateway="isolated OneBot reverse WebSocket", replies=receipts, model="loopback", turns=turns)
