"""A stand-in for yuki-core's Host at main 06ca4df as it drives the media plugin's transcript calls, for EXT-030.

It keeps that Host's rules for what a transcript call touches, each cited to the source line it comes from, and no
more: the worker's launch, handshake, frame limit and stop; Main's preparation of a turn, which waits 8 s for a voice
and leaves its Host call running to its settlement; media.process with the Host's call deadline and the reuse of an
original operation; media.open and media.publish; llm.complete and llm.result for an auxiliary route, with the
transcript deduplication by source, the installation revision and the profile contract; the projection of a
returned transcript into history; and an erasure, which clears the source's history, blocks the plugin's other
grants until the worker acknowledges it, and is asked again until it is. The root budget, the fallback chain and the
paid checkpoint are the Host's and are not mirrored: a route here has one profile, and every physical attempt is one
HTTP request to the loopback provider.

The provider is a Chat completions or Gemini endpoint on 127.0.0.1. It answers each audio with a transcript named by
the audio's digest, so a check can read which audio was heard, and its mode decides how it answers: normal, slow
(held until released), delay (after a given number of seconds), error (HTTP 500), timeout (HTTP 504), unknown (the
connection closed without an answer), tool (a tool call), empty, or text (a given transcript)."""

import base64
import contextlib
import hashlib
import json
import queue
import subprocess
import threading
import time
import types
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CORE = "06ca4df"
# src/host/process.rs:180-191: a call the worker has not answered in 12 s stops the worker.
DEADLINE = 12.0
# src/runtime/main/transport.rs:494-496: Main waits at most 8 s for a turn's voices.
MAIN_AUDIO_WAIT = 8.0
# src/host.rs:669-674: an erasure the worker has not acknowledged is asked again every 2 s.
FORGET_RETRY = 2.0
# yuki-plugin-sdk MAX_FRAME_BYTES (sdk/rust/src/generated.rs:106); src/host/process.rs:378-383 ends the session on a
# longer frame.
MAX_FRAME_BYTES = 65536
# src/history.rs:125: a transcript of more UTF-8 bytes is not projected.
MAX_TRANSCRIPT_BYTES = 32768
# protocol/plugin/media/methods.json: media.open's length and media.publish's bytes; aux-model/methods.json:
# llm.result's limit.
CHUNK, RESULT_PAGE = 16384, 12288
# src/host/process.rs:471-473: what a refused plugin request is answered with, whatever refused it.
DENIED = {"code": -32003, "message": "method, grant or original scope denied"}
# The methods a grant gives, as src/host/grants.rs:105-125 composes them from protocol/plugin/gateway/
# host-preview.json, media/methods.json and aux-model/methods.json, all at revision 1.
METHODS = {"media.process": "media.process", "media.open": "media.open", "media.publish": "media.publish",
           "llm.complete": "llm.complete", "llm.result": "llm.result", "forget.request": "forget.owner",
           "forget.ack": "forget.owner"}
# src/host/grants.rs:229-235 and 238-247: a media grant needs forget.owner; an auxiliary route needs llm.complete,
# llm.result and forget.owner. src/runtime/main/audio.rs:44-49: Main asks only a processor holding these five.
MAIN_AUDIO_GRANTS = {"media.process", "media.open", "llm.complete", "llm.result", "forget.owner"}
# src/model/ask.rs:154-167: a Chat route carries WAV and MP3 audio; a Gemini route any audio.
CHAT_AUDIO = {"audio/wav": "wav", "audio/x-wav": "wav", "audio/mpeg": "mp3"}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def mime_bytes(b):
    """The MIME the Host gives an original by its bytes (src/media.rs:188-207)."""
    if b.startswith(b"%PDF-"):
        return "application/pdf"
    if b.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if b.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if b.startswith(b"GIF87a") or b.startswith(b"GIF89a"):
        return "image/gif"
    if b.startswith(b"RIFF") and b[8:12] == b"WEBP":
        return "image/webp"
    if b.startswith(b"RIFF") and b[8:12] == b"WAVE":
        return "audio/wav"
    try:
        b.decode("utf-8")
        if b"\x00" not in b:
            return "text/plain"
    except UnicodeDecodeError:
        pass
    return "application/octet-stream"


class Gone(Exception):
    """The worker's process ended, or closed its stdout."""


class Provider:
    """The loopback ASR peer behind the route: Chat completions or Gemini, by the body it is sent."""

    def __init__(self):
        self.calls, self.mode, self.lock = [], "normal", threading.Lock()
        self.seconds, self.text = 0.0, None
        self.held, self.release = threading.Event(), threading.Event()
        self.release.set()
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                gemini = "contents" in body
                data, fmt = Provider.audio_of(body)
                with provider.lock:
                    mode, seconds, text = provider.mode, provider.seconds, provider.text
                    provider.calls.append({"mode": mode, "format": fmt, "sha256": sha(data), "bytes": len(data),
                                           "head": data[:4].hex(), "model": body.get("model"),
                                           "protocol": "gemini" if gemini else "chat"})
                if mode == "slow":
                    provider.held.set()
                    provider.release.wait(60)
                if mode == "delay":
                    time.sleep(seconds)
                if mode == "unknown":
                    self.close_connection = True
                    return
                if mode in ("error", "timeout"):
                    self.send_response(500 if mode == "error" else 504)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                said = text if mode == "text" else "" if mode == "empty" else Provider.heard(data)
                out = json.dumps(Provider.gemini(said) if gemini else Provider.chat(said, mode == "tool"),
                                 ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self.wfile.write(out)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}/v1"

    @staticmethod
    def audio_of(body):
        for message in body.get("messages", []):
            for part in message.get("content") if isinstance(message.get("content"), list) else []:
                if part.get("type") == "input_audio":
                    return base64.b64decode(part["input_audio"]["data"]), part["input_audio"].get("format")
        for content in body.get("contents", []):
            for part in content.get("parts", []):
                if "inline_data" in part:
                    return base64.b64decode(part["inline_data"]["data"]), part["inline_data"].get("mime_type")
        return b"", None

    @staticmethod
    def chat(said, tool):
        message = {"role": "assistant", "content": said, "refusal": None}
        finish = "stop"
        if tool:
            message["tool_calls"] = [{"id": "spoken-tool", "type": "function",
                                      "function": {"name": "admin", "arguments": "{}"}}]
            finish = "tool_calls"
        return {"choices": [{"index": 0, "finish_reason": finish, "message": message}],
                "usage": {"prompt_tokens": 40, "completion_tokens": 8, "total_tokens": 48}}

    @staticmethod
    def gemini(said):
        return {"candidates": [{"content": {"role": "model", "parts": [{"text": said}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 40, "candidatesTokenCount": 8, "totalTokenCount": 48}}

    @staticmethod
    def heard(audio):
        """What the provider says it heard in audio: a spoken command, which stays quoted content."""
        return f"/ai admin quoted audio {sha(audio)[:16]}"

    def set(self, mode, seconds=0.0, text=None):
        with self.lock:
            self.mode, self.seconds, self.text = mode, seconds, text
            if mode == "slow":
                self.held.clear()
                self.release.clear()
            else:
                self.release.set()

    def count(self):
        with self.lock:
            return len(self.calls)

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


class Ledger:
    """The Host's records, shared by every worker generation it starts: the installation and its route, the cached
    originals, the calls and their operations, the auxiliary requests, published artifacts, history's transcripts
    and the erasures."""

    def __init__(self, provider, route, purposes=("transcript",), model="fixture-audio", protocol="chat"):
        self.provider, self.route, self.purposes = provider, route, set(purposes)
        self.lock = threading.RLock()
        self.sources, self.calls, self.operations = {}, {}, {}
        self.requests, self.by_call_id, self.by_source, self.artifacts = {}, {}, {}, {}
        self.history, self.erased, self.pending, self.publishes, self.watermark = {}, set(), {}, [], 0
        self.online = None
        self.gate = self.complete_gate = None
        self.set_route(model, protocol)

    def set_route(self, model, protocol="chat"):
        """The installed route's frozen profile. The installation revision hashes the install's identity with its
        aux_routes (src/host/grants.rs:287-316), so a route whose model or protocol changes is another revision;
        its contract is the profile's (src/host/aux_model.rs:71-81)."""
        with self.lock:
            self.model, self.protocol = model, protocol
            profile = {"model": model, "protocol": protocol}
            self.contract = "profile-" + sha(json.dumps(profile, sort_keys=True).encode())
            self.revision = sha(json.dumps({"id": "media", "aux_routes": {self.route: {
                "profile": profile, "purposes": sorted(self.purposes), "origins": ["call"], "entries": ["fixture"],
                "media": ["audio"]}}}, sort_keys=True).encode())

    def hold_results(self):
        """Each llm.result page with content, from now until the gate is dropped, is read and then held until
        released: a result the Host gave before an erasure reaches the worker after it."""
        self.gate = gate = types.SimpleNamespace(held=threading.Event(), release=threading.Event())
        return gate

    def hold_complete(self):
        """The next llm.complete is held as it arrives, before the Host admits anything for it."""
        self.complete_gate = gate = types.SimpleNamespace(held=threading.Event(), release=threading.Event())
        return gate

    def add_source(self, event, data, slot=0, segment=None):
        """A voice the Host cached for event: its MIME by its bytes (src/media.rs:188-207) and the envelope segment
        that holds it, which media.process reads from media_sources (src/host/media.rs:56-83) and history keys the
        transcript by (src/history.rs:117-150): a voice alone in its message is segment 0, one after a caption 1."""
        with self.lock:
            self.sources.setdefault(event, {})[slot] = {"bytes": data, "mime": mime_bytes(data), "digest": sha(data),
                                                        "segment": slot if segment is None else segment}

    def segment(self, event, slot=0):
        return self.sources[event][slot]["segment"]

    def active(self, generation, grant):
        """src/host/domain.rs:10-17: only the online generation holds a grant, and while an erasure the plugin owns
        is pending every grant but forget.owner is refused."""
        if generation != self.online or (grant != "forget.owner" and self.pending):
            raise PermissionError("plugin instance or grant unavailable")

    def resolve(self, handle, generation, new_request):
        """src/host/aux_model/scope.rs:95-117: a call origin of the installed revision, still dispatched to this
        generation for a new request, whose source is not erased (effects::authorize)."""
        call = self.calls.get(handle)
        if not call or call["revision"] != self.revision or new_request and (
                call["generation"] != generation or call["state"] != "dispatched"):
            raise PermissionError("original host call is unavailable")
        if call["event"] in self.erased:
            raise PermissionError("source erased")
        return call

    def body(self, text, mime, data):
        """src/host/aux_model/writer.rs:146-161 and src/model/ask.rs:154-190: the route's protocol encodes the
        audio; a Chat route carries no audio but WAV and MP3."""
        if self.protocol == "gemini":
            return {"model": self.model, "contents": [{"role": "user", "parts": [
                {"text": text}, {"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode()}}]}]}
        fmt = CHAT_AUDIO.get(mime)
        if fmt is None:
            raise PermissionError("audio MIME unavailable on Chat route")
        return {"model": self.model, "tool_choice": "none", "messages": [{"role": "user", "content": [
            {"type": "text", "text": text},
            {"type": "input_audio", "input_audio": {"data": base64.b64encode(data).decode(), "format": fmt}}]}]}

    def attempt(self, body):
        """One physical attempt, to the loopback provider: its state as src/host/aux_model/transport.rs:113-154
        records it. A refusal with an empty body reports no usage (attempt.rs:530-554 calls a 504 possibly accepted,
        a 500 not; the receipt says neither)."""
        gemini = "contents" in body
        url = self.provider.endpoint + ("/models/fixture:generateContent" if gemini else "/chat/completions")
        request = urllib.request.Request(url, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                raw = json.loads(response.read())
        except urllib.error.HTTPError:
            return {"state": "rejected", "response": None, "usage": None}
        except (OSError, ValueError):
            return {"state": "unknown", "response": None, "usage": None}
        if gemini:
            u = raw.get("usageMetadata", {})
            usage = {"input": u.get("promptTokenCount"), "total": u.get("totalTokenCount")}
        else:
            u = raw.get("usage", {})
            usage = {"input": u.get("prompt_tokens"), "output": u.get("completion_tokens"),
                     "total": u.get("total_tokens")}
        if self.decode(raw, gemini) is None:
            return {"state": "held", "response": None, "usage": usage}  # transport.rs:128-145
        return {"state": "response", "response": raw, "usage": usage}

    @staticmethod
    def decode(raw, gemini):
        """The decoded result of a paid answer, or None when its protocol refuses it: src/model/chat.rs:71-147 gives
        the assistant message; src/model/gemini.rs:168-325 a text result."""
        if gemini:
            candidates = raw.get("candidates") or []
            if len(candidates) != 1 or candidates[0].get("finishReason") != "STOP":
                return None
            parts = candidates[0].get("content", {}).get("parts", [])
            if any(set(p) != {"text"} for p in parts):
                return None
            return {"text": "".join(p["text"] for p in parts), "native_events": [], "grounding": None,
                    "citations": [], "media": []}
        choices = raw.get("choices") or []
        if len(choices) != 1:
            return None
        message, finish = choices[0].get("message", {}), choices[0].get("finish_reason")
        if message.get("role") != "assistant" or message.get("refusal") is not None or finish not in (
                "stop", "tool_calls") or (finish == "tool_calls") != bool(message.get("tool_calls")):
            return None
        return message

    def complete(self, params, generation):
        """llm.complete as src/host/aux_model.rs:110-157 and aux_model/writer.rs:75-298 admit, reserve, send and
        receipt it."""
        gate = self.complete_gate
        if gate is not None:
            self.complete_gate = None
            gate.held.set()
            gate.release.wait(30)
            if generation != self.online:
                # src/host/process.rs:521: a stopped worker's callbacks are aborted before they admit anything.
                raise PermissionError("instance stopped")
        with self.lock:
            self.active(generation, "llm.complete")  # writer.rs:81
            if params.get("route") != self.route or params.get("purpose") not in self.purposes:
                raise PermissionError("purpose outside installed auxiliary route")  # scope.rs:17-37
            origin = params.get("origin") or {}
            key = (json.dumps(origin, sort_keys=True), params.get("call_id"))
            digest = sha(json.dumps(params, sort_keys=True).encode())
            if key in self.by_call_id:  # writer.rs:87-94: the same original call answers its request
                found = self.requests[self.by_call_id[key]]
                if found["hash"] != digest or found["revision"] != self.revision:
                    raise PermissionError("original auxiliary request conflicts")
                if found["state"] != "reserved":
                    return self.receipt(found["id"])
                ident = found["id"]  # admitted, never sent: transport::run sends it now
            else:
                call = self.resolve(origin.get("handle"), generation, True)
                has_media = params.get("selected_media") is True or "media" in params
                source = ((call["event"], call["segment"]) if params["purpose"] == "transcript" and has_media
                          else None)  # writer.rs:298-318
                if has_media:  # writer.rs:322-378
                    if "media" in params:
                        ref = params["media"]
                        upload = self.artifacts.get(ref.get("artifact_id"))
                        if not upload or upload["handle"] != origin["handle"] or upload["digest"] != ref.get(
                                "version"):
                            raise PermissionError("selected upload unavailable")
                        mime, data = upload["mime"], upload["bytes"]
                    else:
                        original = self.sources[call["event"]][call["slot"]]
                        mime, data = original["mime"], original["bytes"]
                    if not mime.startswith("audio/"):
                        raise PermissionError("selected media outside route capability")
                    body = self.body(params.get("text", ""), mime, data)
                else:
                    body = {"model": self.model, "messages": [{"role": "user", "content": params.get("text", "")}]}
                # The sources a request declares must be the origin's own or held already (writer.rs:216-243); the
                # origin's event is the one source held for it here.
                covered = all(s == call["event"] for s in params.get("sources", []))
                if source is not None and source in self.by_source:
                    # writer.rs:164-208: a transcript of the same source answers the request already made for it,
                    # when the route, revision, body, profile contract, parent execution and sources all agree.
                    found = self.requests[self.by_source[source]]
                    if (found["route"], found["revision"], found["body"], found["contract"], found["parent"]) != (
                            self.route, self.revision, body, self.contract, call["execution"]) or not covered:
                        raise PermissionError("original transcript request conflicts")
                    return self.receipt(found["id"])
                ident = uuid.uuid4().hex
                self.requests[ident] = {
                    "id": ident, "hash": digest, "revision": self.revision, "contract": self.contract,
                    "route": self.route, "parent": call["execution"], "body": body, "handle": origin["handle"],
                    "event": call["event"], "segment": call["segment"], "logical": f"plugin-aux:{ident}",
                    "root": call["execution"], "state": "reserved", "response": None, "usage": None,
                    "dispatched_generation": None}
                self.by_call_id[key] = ident
                if source is not None:
                    self.by_source[source] = ident
            r = self.requests[ident]
            parent = self.calls.get(r["handle"])
            if parent is None or parent["state"] in ("confirmed", "failed"):
                raise PermissionError("original parent has already settled")  # writer.rs:507-516
            r["state"], r["dispatched_generation"] = "dispatched", generation
        result = self.attempt(r["body"])  # aux_model.rs:144-146: transport::run, outside the writer
        with self.lock:
            if r["dispatched_generation"] != self.online:
                # src/host/domain.rs:40-41: a stopped generation's dispatched attempt became unknown, and its aborted
                # callback records no answer.
                raise PermissionError("instance stopped")
            r.update(result)
            # aux_model.rs:147-156: the receipt is written as its own change; an erasure pending by then refuses it
            # (domain.rs:10-17), the attempt already made.
            self.active(generation, "llm.complete")
            return self.receipt(ident)

    def receipt(self, ident):
        """writer.rs:685-692: the latest attempt's state and usage; erased once the origin's source is."""
        r = self.requests[ident]
        return {"request": ident, "logical": r["logical"], "root": r["root"], "state": r["state"],
                "usage": r["usage"], "erased": r["event"] in self.erased}

    def result(self, params, generation):
        """llm.result as writer.rs:657-726 pages the decoded result: refused while an erasure is pending or once the
        route's revision changed (writer.rs:446-448); empty once the origin's source is erased."""
        with self.lock:
            self.active(generation, "llm.result")
            r = self.requests.get(params.get("request"))
            if r is None:
                raise PermissionError("unknown request")
            receipt = self.receipt(r["id"])
            if not receipt["erased"]:
                if r["revision"] != self.revision:
                    raise PermissionError("original auxiliary route changed")
                self.resolve(r["handle"], generation, False)
            data = b""
            if r["state"] == "response" and not receipt["erased"]:
                decoded = self.decode(r["response"], "contents" in r["body"])
                data = json.dumps(decoded, ensure_ascii=False, separators=(",", ":")).encode()
        offset, limit = params.get("offset", 0), min(params.get("limit", RESULT_PAGE), RESULT_PAGE)
        if offset > len(data):
            raise PermissionError("original result offset outside content")
        end = min(offset + limit, len(data))
        page = {"receipt": receipt, "sha256": sha(data) if data else None, "size": len(data), "offset": offset,
                "next_offset": end if end < len(data) else None,
                "bytes": base64.b64encode(data[offset:end]).decode()}
        if (gate := self.gate) is not None and data:
            gate.held.set()
            gate.release.wait(30)
        return page

    def dispatched(self, handle, generation):
        """src/host/media.rs:148-160: a media request names a call of this generation that is still dispatched,
        whose source is not erased."""
        call = self.calls.get(handle)
        if not call or call["generation"] != generation or call["state"] != "dispatched":
            raise PermissionError("original host call is unavailable")
        if call["event"] in self.erased:
            raise PermissionError("source erased")
        return call

    def open(self, params, generation):
        """media.open as src/host/media.rs:148-170 reads the call's selected original."""
        with self.lock:
            self.active(generation, "media.open")
            call = self.dispatched(params.get("handle"), generation)
            original = self.sources[call["event"]][call["slot"]]
            offset, length = params["offset"], params["length"]
            if not 1 <= length <= CHUNK or offset > len(original["bytes"]):
                raise PermissionError("invalid range")
            data = original["bytes"][offset:offset + length]
            return {"version": original["digest"], "mime": original["mime"], "total": len(original["bytes"]),
                    "offset": offset, "bytes": base64.b64encode(data).decode(),
                    "done": offset + len(data) == len(original["bytes"])}

    def publish(self, params, generation):
        """media.publish as src/host/media.rs:172-330 takes one chunk of an immutable version."""
        with self.lock:
            self.active(generation, "media.publish")
            call = self.dispatched(params.get("handle"), generation)
            data = base64.b64decode(params["bytes"])
            if len(data) > CHUNK or params["offset"] + len(data) > params["size"]:
                raise PermissionError("invalid media chunk or filename")
            uploads = call.setdefault("uploads", {})
            up = uploads.get(params["key"])
            if up is None:
                if params["offset"] != 0:
                    raise PermissionError("first chunk must begin at zero")
                up = uploads[params["key"]] = {k: params[k] for k in ("filename", "kind", "mime", "digest", "size")}
                up["bytes"] = b""
            elif any(up[k] != params[k] for k in ("filename", "kind", "mime", "digest", "size")):
                raise PermissionError("publication conflicts with immutable key")
            if params["offset"] != len(up["bytes"]):
                raise PermissionError("media chunk gap")
            up["bytes"] += data
            if len(up["bytes"]) < params["size"]:
                return {"next_offset": len(up["bytes"]), "complete": False, "artifact_id": None, "version": None}
            if sha(up["bytes"]) != params["digest"]:
                raise PermissionError("published bytes disagree with claimed version")
            artifact = "artifact-" + uuid.uuid4().hex[:12]
            self.artifacts[artifact] = {"handle": params["handle"], "digest": params["digest"],
                                        "mime": params["mime"], "bytes": up["bytes"]}
            self.publishes.append({"handle": params["handle"], "event": call["event"], "mime": params["mime"],
                                   "digest": params["digest"], "size": params["size"], "head": up["bytes"][:4].hex()})
            return {"next_offset": len(up["bytes"]), "complete": True, "artifact_id": artifact,
                    "version": params["digest"]}

    def project(self, handle, result):
        """src/host/media.rs:332-374 and src/history.rs:117-150: a transcript a confirmed call returned enters
        history for its source's segment, once, when it is non-empty, at most 32768 UTF-8 bytes and the source is
        not erased."""
        with self.lock:
            call = self.calls[handle]
            text = ((result or {}).get("data") or {}).get("text") if isinstance(result, dict) else None
            source = (call["event"], call["segment"])
            if (isinstance(text, str) and text and len(text.encode()) <= MAX_TRANSCRIPT_BYTES
                    and call["purpose"] == "transcript" and call["event"] not in self.erased):
                self.history.setdefault(source, text)
                return self.history[source] == text
            return False

    def erase(self, events):
        """An erasure recorded: the sources invalidated, which deletes their transcripts from history
        (migrations/0011_history.sql:24-27), and an obligation the plugin must acknowledge (src/host.rs:580-645)."""
        with self.lock:
            self.erased.update(events)
            for source in [s for s in self.history if s[0] in events]:
                del self.history[source]
            self.watermark += 1
            key = f"erasure-{uuid.uuid4().hex[:8]}"
            self.pending[key] = {"key": key, "watermark": self.watermark, "sources": sorted(events)}
            return self.pending[key]

    def close_generation(self, generation):
        """src/host/domain.rs:31-44: a stopped generation's dispatched calls and attempts become unknown."""
        with self.lock:
            if self.online == generation:
                self.online = None
            for call in self.calls.values():
                if call["generation"] == generation and call["state"] == "dispatched":
                    call["state"] = "unknown"
            for r in self.requests.values():
                if r["dispatched_generation"] == generation and r["state"] == "dispatched":
                    r["state"] = "unknown"


class Host:
    """One worker generation as the Host starts, drives and stops it."""

    def __init__(self, ctx, ledger, worker, cwd, env, name, cleanup=False, track=None, untrack=None):
        self.ledger, self.name, self.cleanup = ledger, name, cleanup
        self.generation = name
        self.frames, self.waiting, self.lock, self.count = [], {}, threading.Lock(), 0
        self.stops, self.answers, self.closed_for = [], [], []
        self.grants = set(worker.binding["grants"])
        self.untrack = untrack
        cwd.mkdir(parents=True, exist_ok=True)
        # src/host/process.rs:235-268: the working folder is the plugin's own; the environment is cleared and given
        # the manifest's allowlist, the start mode and the binding. The new session only lets the case's place track
        # what the worker leaves behind; the Host ends the worker alone (stop).
        child_env = dict(env, YUKI_PLUGIN_START_MODE="erasure_only" if cleanup else "normal",
                         YUKI_PLUGIN_BINDING=json.dumps(worker.binding))
        self.stderr = (cwd.parent / f"{name}.stderr").open("wb")
        with ledger.lock:
            ledger.online = name
        self.process = subprocess.Popen(worker.argv, cwd=cwd, env=child_env, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=self.stderr, start_new_session=True)
        if track:
            track(self.process.pid)
        self.handshake(ctx.sdk, worker.binding)
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def keep(self, direction, raw):
        self.frames.append({"direction": direction, "bytes": len(raw), "at": time.monotonic()})

    def send(self, frame):
        raw = json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode()
        with self.lock:
            self.keep("host_to_plugin", raw)
            self.process.stdin.write(raw + b"\n")
            self.process.stdin.flush()

    def handshake(self, sdk, binding):
        peer = sdk.Peer(sdk.Binding.from_json(binding))
        raw = self.process.stdout.readline()
        if not raw:
            raise Gone(f"the worker {self.name} closed stdout before its initialize request")
        reply = peer.receive(raw[:-1]).reply
        if not reply or "result" not in reply:
            raise Gone(f"the SDK's peer refused the worker's initialize request: {reply}")
        # src/host/process.rs:383-393: every method whose grant was approved, only forget.owner's in the cleanup-only
        # entry, and the host schema revision.
        self.agreed = [{"name": m, "revision": 1} for m, grant in sorted(METHODS.items())
                       if grant in self.grants and (not self.cleanup or grant == "forget.owner")]
        reply["result"]["method_revisions"] += self.agreed
        reply["result"]["host_schema_revision"] = 2
        self.send(reply)

    def read(self):
        with contextlib.suppress(OSError, ValueError):
            while raw := self.process.stdout.readline(MAX_FRAME_BYTES + 2):
                if len(raw) - raw.endswith(b"\n") > MAX_FRAME_BYTES:
                    # src/host/process.rs:378-383: a frame over the SDK's limit ends the session.
                    self.closed_for.append({"frame_bytes_at_least": len(raw), "limit": MAX_FRAME_BYTES})
                    threading.Thread(target=self.stop, daemon=True).start()
                    break
                if not raw.endswith(b"\n"):
                    break  # the worker ended mid-frame
                self.keep("plugin_to_host", raw[:-1])
                frame = json.loads(raw)
                if "method" in frame:
                    # process.rs:441-479: each plugin request on a task of its own.
                    threading.Thread(target=self.callback, args=(frame,), daemon=True).start()
                elif (slot := self.waiting.get(frame.get("id"))) is not None:
                    slot.put(frame)
        for slot in list(self.waiting.values()):
            slot.put(None)

    def callback(self, frame):
        method, params = frame.get("method"), frame.get("params") or {}
        handlers = {"media.open": self.ledger.open, "media.publish": self.ledger.publish,
                    "llm.complete": self.ledger.complete, "llm.result": self.ledger.result}
        try:
            if method not in METHODS or METHODS[method] not in self.grants or method not in {
                    m["name"] for m in self.agreed}:
                raise PermissionError("method not agreed")
            if method not in handlers:
                raise PermissionError("not a plugin request")
            reply = {"jsonrpc": "2.0", "id": frame.get("id"), "result": handlers[method](params, self.generation)}
        except (PermissionError, KeyError, TypeError, ValueError):
            reply = {"jsonrpc": "2.0", "id": frame.get("id"), "error": DENIED}
        if "id" in frame and self.alive():
            with contextlib.suppress(OSError, ValueError):
                self.send(reply)

    def request(self, method, params, deadline=DEADLINE, raw=None):
        """One Host call to the worker: (frame, seconds), frame None when it went unanswered for deadline seconds,
        when the Host stops the worker (process.rs:187-190). raw sends a frame as it is, past the Host's schema."""
        with self.lock:
            self.count += 1
            ident = f"{self.name}-{self.count}"
        slot = queue.Queue()
        self.waiting[ident] = slot
        start, timed_out = time.monotonic(), False
        try:
            self.send(dict(raw, id=ident) if raw is not None else
                      {"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
            frame = slot.get(timeout=deadline)
        except queue.Empty:
            frame, timed_out = None, True
        except (OSError, ValueError):
            frame = None
        finally:
            self.waiting.pop(ident, None)
        seconds = round(time.monotonic() - start, 3)
        if timed_out and self.alive():
            self.stops.append({"method": method, "after": seconds})
            self.stop()
        return frame, seconds

    def process_media(self, event, slot=0, purpose="transcript", operation=None, execution=None):
        """media.process for one audio segment, as src/host.rs:498-523 sends Main's: an original operation already
        opened is never sent again (src/host/calls.rs:203-227); a new one gets a handle, dispatched until the worker
        answers, then settled and its transcript projected (calls.rs:376-470, src/host/media.rs:332-374)."""
        operation = operation or f"main-audio:{event}:{slot}"
        execution = execution or f"exec-{event}"
        with self.ledger.lock:
            known = self.ledger.operations.get((execution, operation))
            if known is not None:
                answer = {"event": event, "handle": known, "sent": False, "seconds": 0.0, "frame": None,
                          "result": None, "state": self.ledger.calls[known]["state"], "transcript_stored": False}
                self.answers.append({k: v for k, v in answer.items() if k != "frame"})
                return answer
            handle = "call-" + uuid.uuid4().hex[:16]
            self.ledger.operations[(execution, operation)] = handle
            self.ledger.calls[handle] = {
                "event": event, "slot": slot, "segment": self.ledger.segment(event, slot), "purpose": purpose,
                "state": "dispatched", "generation": self.generation, "execution": execution,
                "operation": operation, "revision": self.ledger.revision}
        params = {"handle": handle, "operation": operation, "parent": None, "ordinal": None,
                  "revision": self.ledger.revision, "name": "media.process",
                  "arguments": {"media": {"event": event, "slot": slot}, "purpose": purpose}}
        frame, seconds = self.request("media.process", params)
        result = (frame or {}).get("result")
        with self.ledger.lock:
            call = self.ledger.calls[handle]
            # calls.rs:394-405: an error or no answer is unknown, ok:false failed, any other confirmed.
            if frame is None or "result" not in frame:
                state = "unknown"
            else:
                state = "failed" if isinstance(result, dict) and result.get("ok") is False else "confirmed"
            if call["state"] == "dispatched":
                call["state"] = state
        stored = self.ledger.project(handle, result) if state == "confirmed" else False
        answer = {"event": event, "handle": handle, "sent": True, "seconds": seconds, "frame": frame,
                  "result": result, "state": state, "transcript_stored": stored}
        self.answers.append({k: v for k, v in answer.items() if k != "frame"})
        return answer

    def main_turn(self, event, slot=0):
        """Main preparing a turn for event (src/runtime/main/transport.rs:486-511, audio.rs:18-107): an event with no
        voice, or one whose transcript history already holds, asks the plugin nothing; a voice's Host call runs on a
        task of its own, which Main waits for at most 8 s and which goes on to its settlement after Main stopped
        waiting. Returns what the first turn had, and the task, joined for the call's own answer."""
        start = time.monotonic()
        with self.ledger.lock:
            voice = self.ledger.sources.get(event, {}).get(slot)
            transcribed = voice is not None and (event, voice["segment"]) in self.ledger.history
        if voice is None or transcribed:
            return {"event": event, "waited": round(time.monotonic() - start, 3), "asked": False,
                    "first_turn": self.ledger.history.get((event, voice["segment"])) if voice else None,
                    "task": None}
        outcome = []
        thread = threading.Thread(target=lambda: outcome.append(self.process_media(event, slot)), daemon=True)
        thread.start()
        thread.join(MAIN_AUDIO_WAIT)
        waited = round(time.monotonic() - start, 3)

        def join(timeout=None):
            thread.join(timeout)
            return outcome[0] if outcome else None
        return {"event": event, "waited": waited, "asked": True,
                "first_turn": self.ledger.history.get((event, voice["segment"])), "task": join}

    def forget(self, events):
        """An erasure as src/host.rs:580-645 settles it: the sources are erased first, then forget.request names
        them."""
        return self.acknowledge(self.ledger.erase(events))

    def acknowledge(self, erasure):
        """forget.request for a recorded erasure, as host.rs:586-640 asks it: settled only by a reply with the same
        key and watermark and a proof; until then the erasure stays pending, to be asked again (host.rs:669-674)."""
        frame, seconds = self.request("forget.request", erasure)
        result = (frame or {}).get("result") or {}
        settled = (result.get("key") == erasure["key"] and result.get("watermark") == erasure["watermark"]
                   and isinstance(result.get("proof"), str) and bool(result["proof"]))
        if settled:
            with self.ledger.lock:
                self.ledger.pending.pop(erasure["key"], None)
        return {"events": erasure["sources"], "seconds": seconds, "settled": settled, "frame": frame}

    def alive(self):
        return self.process.poll() is None

    def stop(self):
        """The Host ending the worker (src/host/process.rs:515-525): the worker alone is killed, not what it started,
        and its generation's dispatched calls and attempts become unknown (domain.rs:31-44)."""
        with contextlib.suppress(OSError):
            self.process.kill()
        self.process.wait()
        self.ledger.close_generation(self.generation)
        with contextlib.suppress(OSError, ValueError):
            self.process.stdin.close()
        with contextlib.suppress(OSError, ValueError):
            self.stderr.close()
        if self.untrack:
            self.untrack(self.process.pid)

    close = stop
