"""Stickers on the packaged Telegram gateway: stdio with a fixture Host, and a loopback Bot API."""
import base64
from email import policy
from email.parser import BytesParser
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time

from gateway_main import bot_process

UPSTREAM = "tests/unit/test_sticker_platforms.py::"
SENDS = UPSTREAM + "test_telegram_sticker_upload_preserves_real_content_and_method"
CHAT = {"bot": "101", "chat": "-1001"}
CONFIRMED = [{"state": "confirmed", "locator": "-1001:23"}]
# The collection's format, what the Host's own page calls such bytes, the attachment kind, and upstream's answer.
FORMATS = (("image/webp", "image/webp", "image", "sendSticker", "sticker"),
           ("application/x-tgsticker", "application/gzip", "file", "sendSticker", "sticker"),
           ("video/webm", "video/webm", "file", "sendSticker", "sticker"),
           ("image/gif", "image/gif", "image", "sendAnimation", "animation"),
           ("image/png", "image/png", "image", "sendPhoto", "photo"))
RECEIVED = (({}, "image"), ({"is_animated": True}, "file"), ({"is_video": True}, "video"))


def received(number, flags):
    return {"message_id": number, "date": 1792368000, "chat": {"id": -1001, "type": "supergroup"}, "from": {"id": 42},
            "sticker": {"file_id": f"original-{number}", "width": 64, "height": 64, "emoji": "笑",
                        "thumbnail": {"file_id": f"still-{number}", "width": 2, "height": 2}, **flags}}


def uploaded(headers, raw):
    header = "Content-Type: " + headers["Content-Type"] + "\r\n\r\n"
    form = BytesParser(policy=policy.default).parsebytes(header.encode() + raw)
    parts = {part.get_param("name", header="content-disposition"): part for part in form.iter_parts()}
    field = next(name for name, part in parts.items() if part.get_filename())
    caption = parts["caption"].get_payload(decode=True).decode() if "caption" in parts else None
    mode = {"parse_mode": parts["parse_mode"].get_payload(decode=True).decode()} if "parse_mode" in parts else {}
    return {**mode, "field": field, "mime": parts[field].get_content_type(), "name": parts[field].get_filename(),
            "caption": caption, "fields": sorted(parts),
            "sha256": hashlib.sha256(parts[field].get_payload(decode=True)).hexdigest()}


def busy(binary, directory):
    """One slow file and two slow sends hold up neither each other nor a message."""
    directory.mkdir()
    slow, uploading, release = threading.Event(), threading.Barrier(3), threading.Event()
    updates, fetched = [], []

    class API(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def answer(self, body):
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except ConnectionError:
                pass

        def do_GET(self):
            fetched.append(self.path.rpartition("/")[2])
            if fetched[-1] == "slow":
                slow.set()
                release.wait(20)
            self.answer(b"file " + fetched[-1].encode())

        def do_POST(self):
            method = self.path.removeprefix("/bot101:fixture/")
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            if method == "getMe":
                result = {"id": 101, "is_bot": True, "username": "OriginalBot"}
            elif method == "getUpdates":
                offset = json.loads(raw).get("offset") or 0
                result = [update for update in list(updates) if update["update_id"] >= offset]
                if not result:
                    time.sleep(.05)
            elif method == "getFile":
                result = {"file_path": "files/" + json.loads(raw)["file_id"]}
            else:
                uploading.wait(8)  # both sends are with Telegram at once, or neither ever ends
                result = {"chat": {"id": -1001}, "message_id": 23, "text": json.loads(raw)["text"]}
            self.answer(json.dumps({"ok": True, "result": result}).encode())

    api = ThreadingHTTPServer(("127.0.0.1", 0), API)
    threading.Thread(target=api.serve_forever, daemon=True).start()
    try:
        with bot_process(binary, directory, api, 101, ("media.open", "gateway.media")) as (send, read):
            def original(number, name):
                send(id=number, method="gateway.media", params={
                    "transfer": name, "namespace": "tg.bot101", "platform": "telegram", "bot_stage": "stage",
                    "media_identity": {"application": "101"}, "source_event": 1, "attachment_index": 0,
                    "segment_index": 0, "kind": "image", "reference": name, "locator": {}, "offset": 0, "length": 24576})

            original(1, "slow")
            assert slow.wait(8)
            original(2, "quick")
            quick = read()
            for number in (3, 4):
                send(id=number, method="gateway.dispatch_part", params={"handle": f"part-{number}", "arguments": {
                    "route": CHAT, "part_ordinal": 0, "part": {"text": "雪"}}})
            uploading.wait(8)
            sent = {frame["id"]: frame.get("result") for frame in (read(), read())}
            updates.append({"update_id": 70, "message": {**received(50, {}), "message_id": 50}})
            message = read()
            waited = not release.is_set()
            send(id=message["id"], result={"event": 1, "accepted": True})
            release.set()
            late = read()
        name = "a file still on its way holds up no other file, no send and no message, and two sends go at once"
        actual = (quick["id"], base64.b64decode(quick["result"]["data"]), sent, message["method"], waited, late["id"],
                  base64.b64decode(late["result"]["data"]))
        expected = (2, b"file quick", {3: CONFIRMED[0], 4: CONFIRMED[0]}, "gateway.inbound", True, 1, b"file slow")
        assert actual == expected, (name, actual, expected)
        return [name]
    finally:
        release.set()
        api.shutdown()
        api.server_close()


def forgetting(binary, directory):
    """Forgetting a message ends the sends and files that depend on it, and no other."""
    directory.mkdir()
    begun, release = threading.Semaphore(0), threading.Event()

    class API(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            method = self.path.removeprefix("/bot101:fixture/")
            asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if method == "getMe":
                result = {"id": 101, "is_bot": True, "username": "OriginalBot"}
            elif method == "getUpdates":
                time.sleep(.05)
                result = []
            else:
                begun.release()
                release.wait(20)
                result = {"chat": {"id": -1001}, "message_id": 23, "text": asked["text"]}
            body = json.dumps({"ok": True, "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except ConnectionError:
                pass

    api = ThreadingHTTPServer(("127.0.0.1", 0), API)
    threading.Thread(target=api.serve_forever, daemon=True).start()
    try:
        with bot_process(binary, directory, api, 101, ("media.open", "forget.owner")) as (send, read):
            # Four are with Telegram at once and two wait for a turn; each depends on its own message.
            for number in range(1, 7):
                send(id=number, method="gateway.dispatch_part", params={"handle": f"part-{number}", "arguments": {
                    "route": CHAT, "part_ordinal": 0, "part": {"text": "雪"}, "sources": [number, 100]}})
            assert all(begun.acquire(timeout=8) for _ in range(4))
            send(id=50, method="forget.request", params={"key": "one", "watermark": 1, "sources": [2, 6]})
            gone = {frame["id"]: frame["result"] for frame in (read(), read(), read())}
            release.set()
            rest = {frame["id"]: frame["result"] for frame in (read(), read(), read(), read())}
        name = "forgetting a message ends the send that depends on it, one under way and one waiting, and no other"
        actual = (gone.pop(50)["key"], gone, rest)
        expected = ("one", {2: {"state": "unknown"}, 6: {"state": "failed"}}, dict.fromkeys((1, 3, 4, 5), CONFIRMED[0]))
        assert actual == expected, (name, actual, expected)
        return [name]
    finally:
        release.set()
        api.shutdown()
        api.server_close()


def naming(binary, directory):
    """Whom a text names comes from the Host by pages, and only that account is linked."""
    directory.mkdir()
    sent = []

    class API(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            method = self.path.removeprefix("/bot101:fixture/")
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            if method == "getMe":
                result = {"id": 101, "is_bot": True, "username": "OriginalBot"}
            elif method == "getUpdates":
                time.sleep(.05)
                result = []
            else:
                if method == "sendMessage":
                    asked = json.loads(raw)
                    sent.append((method, asked["text"], asked.get("parse_mode")))
                else:
                    form = uploaded(self.headers, raw)
                    sent.append((method, form["caption"], form.get("parse_mode")))
                result = {"chat": {"id": -1001}, "message_id": 23}
            body = json.dumps({"ok": True, "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except ConnectionError:
                pass

    api = ThreadingHTTPServer(("127.0.0.1", 0), API)
    threading.Thread(target=api.serve_forever, daemon=True).start()
    passed, numbers = [], iter(range(1, 100))
    file = b"original file"
    media = {"artifact_id": "held", "version": hashlib.sha256(file).hexdigest()}

    def equal(name, actual, expected):
        assert actual == expected, (name, actual, expected)
        passed.append(name)

    def mention(text, name, native, long=0):
        start = text.encode().index(name.encode())
        return {"start": start, "end": start + len(name.encode()), "account": "account", "native": native,
                "label": name[1:] + "x" * long, "assignment": None, "source": 1}

    def source(mentions):
        data = json.dumps(mentions, ensure_ascii=False, separators=(",", ":")).encode()
        return data, {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    try:
        with bot_process(binary, directory, api, 101, ("media.open", "forget.owner")) as (send, read):
            def exchange(method, arguments, mentions=(), broken=False):
                number, pages = next(numbers), 0
                data, described = source(list(mentions))
                if mentions:
                    arguments = {**arguments, "mentions_source": described}
                send(id=number, method=method, params={"handle": f"call-{number}", "arguments": arguments})
                while (frame := read()).get("method") in ("gateway.read_mentions", "media.open"):
                    asked = frame["params"]
                    assert asked["handle"] == f"call-{number}", frame
                    naming = frame["method"] == "gateway.read_mentions"
                    whole = data if naming else file
                    pages += naming
                    piece = whole[asked["offset"]:asked["offset"] + asked["length"]]
                    page = {"offset": asked["offset"], "total": len(whole), "bytes": base64.b64encode(piece).decode(),
                            "done": asked["offset"] + len(piece) == len(whole)}
                    if naming:
                        page["sha256"] = "0" * 64 if broken else described["sha256"]
                    else:
                        page |= {"mime": "text/plain", "version": media["version"]}
                    send(id=frame["id"], result=page)
                assert frame["id"] == number, frame
                return frame, pages

            route = {"route": CHAT}
            text = '雪 @Ice<a href="tg://user?id=7">我</a> & @群友'
            names = [mention(text, "@Ice<a", "42", long=20000), mention(text, "@群友", "guest")]
            planned, pages = exchange("gateway.plan_send", {**route, "message": {"text": text}}, names)
            equal("a text is planned as it is written, once all pages of whom it names have come",
                  (planned["result"], pages), ({"parts": [{"text": text}]}, 2))
            part = {**route, "part_ordinal": 0, "part": {"text": text}}
            answer, _ = exchange("gateway.dispatch_part", part, names)
            equal("a name goes to Telegram as a link to its own account, and nothing in a text makes one",
                  (answer["result"], sent.pop()),
                  (CONFIRMED[0], ("sendMessage", '雪 <a href="tg://user?id=42">@Ice&lt;a</a> href=&quot;tg://user?id=7&quot;'
                                                 "&gt;我&lt;/a&gt; &amp; @群友", "HTML")))
            answer, _ = exchange("gateway.dispatch_part", part)
            equal("a text that names nobody goes out as it is written, without a parse mode",
                  (answer["result"], sent.pop()), (CONFIRMED[0], ("sendMessage", text, None)))
            edge = "雪" * 4094 + "@Ice"
            planned, _ = exchange("gateway.plan_send", {**route, "message": {"text": edge}}, [mention(edge, "@Ice", "42")])
            equal("a name at the end of a full message goes whole into the next one",
                  planned["result"], {"parts": [{"text": "雪" * 4094}, {"text": "@Ice"}]})
            answer, _ = exchange("gateway.dispatch_part", part, names, broken=True)
            refused, _ = exchange("gateway.plan_send", {**route, "message": {"text": text}}, names, broken=True)
            equal("when whom a text names cannot be read, nothing is sent",
                  (answer["result"], "error" in refused, sent), ({"state": "failed"}, True, []))
            caption = "给 @Ice <看>"
            message = {"artifact_id": "held", "attachment_kind": "file", "name": "a.txt", "text": caption}
            named = [mention(caption, "@Ice", "42")]
            planned, _ = exchange("gateway.plan_send", {**route, "message": message, "media": media}, named)
            part, = planned["result"]["parts"]
            answer, _ = exchange("gateway.dispatch_part", {**route, "media": media, "purpose": "deliver",
                                                           "part_ordinal": 0, "part": part}, named)
            equal("a file's caption links whom it names too", (answer["result"], part["caption"], sent),
                  (CONFIRMED[0], caption,
                   [("sendDocument", '给 <a href="tg://user?id=42">@Ice</a> &lt;看&gt;', "HTML")]))
            number = next(numbers)
            _, described = source(names)
            send(id=number, method="gateway.plan_send", params={"handle": "forgotten", "arguments": {
                **route, "message": {"text": text}, "sources": [5], "mentions_source": described}})
            asked = read()
            assert asked["method"] == "gateway.read_mentions", asked
            send(id=99, method="forget.request", params={"key": "one", "watermark": 1, "sources": [5]})
            ended = {frame["id"]: "error" in frame for frame in (read(), read())}
            send(id=asked["id"], error={"code": -32000, "message": "gone"})
            planned, _ = exchange("gateway.plan_send", {**route, "message": {"text": "还在"}})
            equal("forgetting a message ends the plan that reads its names, and a late page changes nothing",
                  (ended, planned["result"]), ({number: True, 99: False}, {"parts": [{"text": "还在"}]}))
        return passed
    finally:
        api.shutdown()
        api.server_close()


def exercise(binary, directory):
    """The assertions that passed, and the upstream nodes they answer."""
    directory.mkdir(parents=True)
    uploads, passed, nodes, numbers = [], [], {}, iter(range(300, 400))
    updates = [{"update_id": 40 + index, "message": {**received(20 + index, flags), "message_id": 30 + index,
                                                     "reply_to_message": received(20 + index, flags)}}
               for index, (flags, _) in enumerate(RECEIVED)]

    class API(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            method = self.path.removeprefix("/bot101:fixture/")
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            if method == "getMe":
                result = {"id": 101, "is_bot": True, "username": "OriginalBot"}
            elif method == "getUpdates":
                offset = json.loads(raw).get("offset") or 0
                result = [update for update in updates if update["update_id"] >= offset]
                if not result:
                    time.sleep(.05)
            else:
                sent = uploaded(self.headers, raw)
                uploads.append({"method": method, **sent})
                result = {"chat": {"id": -1001}, "message_id": 23, sent["field"]: {}}
                if sent["field"] == "animation":
                    result["document"] = {}  # as Telegram answers one
            body = json.dumps({"ok": True, "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except ConnectionError:
                pass

    def equal(name, actual, expected):
        assert actual == expected, (name, actual, expected)
        passed.append(name)
        return name

    api = ThreadingHTTPServer(("127.0.0.1", 0), API)
    threading.Thread(target=api.serve_forever, daemon=True).start()
    try:
        with bot_process(binary, directory, api, 101, ("media.open",)) as (send, read):
            for index, (flags, kind) in enumerate(RECEIVED):
                frame = read()
                assert frame["method"] == "gateway.inbound", frame
                equal(f"a Telegram sticker marked {sorted(flags)} is handed over as {kind} with its emoji"
                      + (" and still picture" if flags else ""),
                      frame["params"]["segments"],
                      [{"type": "media", "kind": kind, "reference": f"original-{20 + index}",
                        "sticker": {"summary": "笑", **({"preview": f"still-{20 + index}"} if flags else {})}},
                       {"type": "reply", "native_id": f"-1001:{20 + index}"}])
                send(id=frame["id"], result={"event": index + 1, "accepted": True})

            def deliver(handle, data, mime, message):
                version = hashlib.sha256(data).hexdigest()
                target = {"route": CHAT, "media": {"artifact_id": handle, "version": version}}

                def exchange(method, arguments):
                    number = next(numbers)
                    send(id=number, method=method, params={"handle": handle, "arguments": arguments})
                    while (frame := read()).get("method") == "media.open":
                        send(id=frame["id"], result={"offset": 0, "total": len(data), "done": True, "mime": mime,
                                                     "version": version, "bytes": base64.b64encode(data).decode()})
                    assert frame["id"] == number and "error" not in frame, frame
                    return frame["result"]

                parts = exchange("gateway.plan_send", {**target, "message": {"artifact_id": handle, **message}})
                return [exchange("gateway.dispatch_part", {**target, "purpose": "deliver", "part_ordinal": index,
                                                           "part": part}) for index, part in enumerate(parts["parts"])]

            for mime, paged, kind, method, field in FORMATS:
                data = b"original " + mime.encode()
                answers = deliver("held-" + mime.replace("/", "-"), data, paged,
                                  {"attachment_kind": kind, "name": "sticker.bin", "sticker": mime})
                name = equal(f"a {mime} sticker is uploaded by {method} as it is, without a caption",
                             (answers, uploads[-1]),
                             (CONFIRMED, {"method": method, "field": field, "mime": mime, "name": "sticker.bin",
                                          "caption": None, "fields": sorted(["chat_id", field]),
                                          "sha256": hashlib.sha256(data).hexdigest()}))
                nodes[f"{SENDS}[{mime}-{method}-{field}]"] = [name]
            data = b"original-gif"
            answers = deliver("explicit", data, "image/gif",
                              {"attachment_kind": "file", "name": "original.gif", "text": "文件附言"})
            name = equal("a GIF sent as a file stays a document with its caption", (answers, uploads[-1]),
                         (CONFIRMED, {"method": "sendDocument", "field": "document", "mime": "image/gif",
                                      "name": "original.gif", "caption": "文件附言",
                                      "fields": ["caption", "chat_id", "document"],
                                      "sha256": hashlib.sha256(data).hexdigest()}))
            nodes[UPSTREAM + "test_telegram_explicit_gif_file_keeps_document_upload_semantics"] = [name]
            equal("each sticker or file asked for made one platform request", len(uploads), len(FORMATS) + 1)
        passed += busy(binary, directory / "busy")
        passed += forgetting(binary, directory / "forgetting")
        passed += naming(binary, directory / "naming")
        return {"assertions": passed, "nodes": nodes}
    finally:
        api.shutdown()
        api.server_close()
