"""Original-Bot Telegram file delivery; separate platform proof from Host authorization."""
import hashlib
import json
import os
import sys
from package import build


def prepare(root, output):
    sys.path.insert(0,str(root / 'tests/peers'))
    from telegram_media_wire import exercise
    from telegram_stickers import exercise as stickers
    package = build(root, 'telegram', output/'packages')
    name = 'yuki-telegram' + ('.exe' if os.name == 'nt' else '')
    result = exercise(output/'packages'/name,output/'work')
    result["delivery"] = outbound(output / "packages" / name, output / "outbound")
    result["witness"] = stickers(output / "packages" / name, output / "stickers")
    (output/'wire.json').write_text(json.dumps(result.pop('wire'),indent=2)+'\n',encoding='utf-8')
    pin = json.loads((root/package['source']['sdk_contract']).read_bytes())
    # Bind this receipt to the inputs actually used by the Windows package builder.
    paths = [root/'catalog/telegram.json',root/package['source']['sdk_contract'],
             root/'ci/package.py',root/'ci/handshake_cargo.py',root/'ci/check.py',
             root/'tests/cases/EXT-004.py',root/'tests/peers/telegram_media_wire.py',
             root/'tests/peers/gateway_main.py', root/'tests/peers/telegram_stickers.py',
             *(root/'plugins/telegram').glob('*'),*(root/'plugins/telegram/src').glob('*.rs')]
    result.update(plugin_sha256=package['artifacts'][name],sdk_sha256=pin['rust_crate_sha256'],
                  sdk_version=pin['sdk']['rust'],sdk_source=pin['source_commit'],
                  source_bindings={p.relative_to(root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
                                   for p in paths if p.is_file() and not p.name.startswith('._')},
                  card_status="PLATFORM_MEDIA_VERIFIED_HOST_AUTHORIZATION_AND_SOCIAL_PENDING")
    (output/'build-receipt.json').write_text(json.dumps(package,indent=2)+'\n',encoding='utf-8')
    return 'telegram-delivery.json',result


def run(root, output):
    from telegram_outbound_check import run as check_original_delivery
    result = check_original_delivery(root, output / "native")
    name = "yuki-telegram.exe" if os.name == "nt" else "yuki-telegram"
    result["delivery"] = outbound(output / "native" / "packages" / name, output / "outbound")
    from telegram_stickers import exercise as stickers
    result["witness"] = stickers(output / "native" / "packages" / name, output / "stickers")
    return "telegram-delivery.json", result


def outbound(binary, directory):
    """Exercise the shipped stdio protocol without a public Bot endpoint."""
    import base64
    from email import policy
    from email.parser import BytesParser
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    import time
    from gateway_main import bot_process

    seen = []
    typing = threading.Event()
    entered = threading.Event()
    release = threading.Event()
    document = b"original bytes"
    topic = {"bot": "101", "chat": "-42", "topic": "17"}
    original = {"execution": "original", "operation": "file", "event_id": 71, "native_id": "-42:61"}
    recall = {"route": topic, "original": original}
    selected = {"artifact_id": "fixture", "version": hashlib.sha256(document).hexdigest()}
    reference = {"event_id": 31, "native_id": "-42:3"}
    caption = "雪" * 1024
    confirmed = {"state": "confirmed", "locator": "-42:61"}
    unknown = {"state": "unknown"}
    failed = {"state": "failed"}

    class API(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            method = self.path.removeprefix("/bot101:fixture/")
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            status = 200
            if method == "getMe":
                result = {"id": 101, "is_bot": True, "username": "OriginalBot"}
            elif method == "getUpdates":
                time.sleep(.05)
                result = []
            elif method == "sendDocument":
                header = "Content-Type: " + self.headers["Content-Type"] + "\r\n\r\n"
                fields = BytesParser(policy=policy.default).parsebytes(header.encode() + raw)
                parts = {part.get_param("name", header="content-disposition"): part
                         for part in fields.iter_parts()}
                assert parts["document"].get_payload(decode=True) == document
                assert parts["document"].get_filename() == "original.txt"
                assert parts["caption"].get_payload(decode=True).decode() == caption
                assert parts["chat_id"].get_content() == "-42"
                assert parts["message_thread_id"].get_content() == "17"
                assert json.loads(parts["reply_parameters"].get_content()) == {
                    "message_id": 3, "allow_sending_without_reply": False}
                seen.append((method, "original.txt"))
                entered.set()
                assert release.wait(7)
                result = {"chat": {"id": -42}, "from": {"id": 101}, "message_thread_id": 17,
                          "reply_to_message": {"message_id": 3}, "message_id": 61, "document": {}}
            else:
                body = json.loads(raw)
                seen.append((method, body))
                if method == "sendChatAction":
                    status = 403
                    typing.set()
                elif method == "deleteMessage" or body.get("text") == "lost":
                    self.close_connection = True
                    return
                elif body.get("text") == "rejected":
                    status = 400
                elif body.get("text") == "malformed":
                    status = 502
                else:
                    result = {"chat": {"id": -42}, "message_id": 72, "message_thread_id": 17}
                    result.update({"wrong-topic": {"message_thread_id": 18},
                                   "wrong-bot": {"from": {"id": 102}},
                                   "wrong-kind": {"photo": [{}]}}[body["text"]])
            if status == 200:
                payload = json.dumps({"ok": True, "result": result}).encode()
            elif status == 502:
                payload = b"private upstream diagnostic"
            else:
                payload = json.dumps({"ok": False, "error_code": status,
                                      "description": "private upstream diagnostic"}).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except ConnectionError:
                pass

    api = ThreadingHTTPServer(("127.0.0.1", 0), API)
    threading.Thread(target=api.serve_forever, daemon=True).start()
    directory.mkdir(parents=True)
    seq = 200

    def request(handle, arguments, method="gateway.dispatch_part"):
        nonlocal seq
        seq += 1
        send(id=seq, method=method, params={"handle": handle, "arguments": arguments})
        return seq

    def result(number):
        message = read()
        assert message["id"] == number and "error" not in message
        return message["result"]

    def exchange(handle, arguments, method="gateway.dispatch_part"):
        return result(request(handle, arguments, method))

    def connect():
        return bot_process(binary, directory, api, 101, ("media.open", "gateway.activity"))

    try:
        with connect() as (send, read):
            for route in ({"bot": "101", "chat": "42"}, topic):
                typing.clear()
                lease = {"lease_id": route["chat"], "ttl_ms": 5000,
                         "route": {**route, "entry": "original"}}
                send(method="gateway.activity", params={**lease, "enabled": True})
                assert typing.wait(5)
                send(method="gateway.activity", params={**lease, "enabled": False})
            plan = exchange("plan", {"route": topic, "media": selected, "reply": reference,
                "message": {"text": caption + "lost", "name": "original.txt", "artifact_id": "fixture",
                            "attachment_kind": "file", "reply_to_event_id": 31}}, "gateway.plan_send")
            first, second = plan["parts"]
            assert first["reply"] == reference and first["caption"] == caption
            assert second == {"text": "lost"}
            file = {"route": topic, "media": selected, "purpose": "deliver", "part_ordinal": 0,
                    "part": first, "reply": reference}
            tail = {"route": topic, "part_ordinal": 1, "part": second}
            assert exchange("file", {**file, "route": {**topic, "bot": "102"}}) == failed
            assert exchange("wrong", {**recall, "route": {**topic, "bot": "102"}}, "gateway.recall") == failed
            dispatch = request("file", file)
            opened = read()
            assert opened["method"] == "media.open"
            assert opened["params"] == {"handle": "file", "offset": 0, "length": 16384}
            send(id=opened["id"], result={"offset": 0, "total": len(document), "done": True,
                "version": selected["version"], "mime": "text/plain",
                "bytes": base64.b64encode(document).decode()})
            assert entered.wait(5)
            assert exchange("file", file) == unknown
            release.set()
            assert result(dispatch) == confirmed
            assert exchange("tail", tail) == unknown
            assert exchange("delete", recall, "gateway.recall") == unknown
            faults = {"rejected": failed, "malformed": unknown, "wrong-topic": unknown,
                      "wrong-bot": unknown, "wrong-kind": unknown}
            for text, expected in faults.items():
                args = {"route": topic, "part_ordinal": 0, "part": {"text": text}}
                assert exchange(text, args) == expected
                assert exchange(text, args) == expected
        with connect() as (send, read):
            assert exchange("file", file) == confirmed
            assert exchange("file", {**file, "route": {**topic, "topic": "19"}}) == failed
            assert exchange("tail", tail) == unknown
            assert exchange("delete-again", recall, "gateway.recall") == unknown
            changed = {**recall, "original": {**original, "native_id": "-42:62"}}
            assert exchange("different", changed, "gateway.recall") == failed
        assert seen == [
            ("sendChatAction", {"chat_id": "42", "action": "typing"}),
            ("sendChatAction", {"chat_id": "-42", "message_thread_id": 17, "action": "typing"}),
            ("sendDocument", "original.txt"),
            ("sendMessage", {"chat_id": "-42", "message_thread_id": 17, "text": "lost"}),
            ("deleteMessage", {"chat_id": "-42", "message_id": 61}),
            *(("sendMessage", {"chat_id": "-42", "message_thread_id": 17, "text": text})
              for text in faults),
        ], seen
        return {"parts": [{"route": topic, "ordinal": 0, "method": "sendDocument", **confirmed},
                          {"route": topic, "ordinal": 1, "method": "sendMessage", **unknown}],
                "recall": {"route": topic, "original": original, **unknown},
                "native_calls": seen, "replayed_after_restart": True, "failures": faults}
    finally:
        release.set()
        api.shutdown()
        api.server_close()


def focused(root, output, binary):
    sys.path.insert(0, str(root / "tests/peers"))
    from gateway_main import telegram
    from telegram_media_wire import exercise
    media = exercise(binary, output / "media")
    media.pop("wire")
    from telegram_stickers import exercise as stickers
    return "telegram-delivery.json", {
        "upstream": "704dd0bb48d25cd2997aa7cb1deb61aa456221d8",
        "plugin_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
        "scope": "Rust stdio with fixture Host and loopback Telegram Bot API",
        "paid_calls": 0, "bot_isolation": telegram(binary, output / "bots"),
        "delivery": outbound(binary, output / "outbound"), "media": media,
        "witness": stickers(binary, output / "stickers"),
    }
