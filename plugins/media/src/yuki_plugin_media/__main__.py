"""The media plugin's worker on the published Python SDK 1.4.

The Host starts the worker in the plugin's own working folder, with its trusted binding in YUKI_PLUGIN_BINDING, or a
binding file named as the first argument, and speaks JSON-RPC over stdio. stdout carries protocol frames only: the
worker keeps the real stdout for frames and points fd 1 and sys.stdout at stderr.

SDK 1.4's host schema has no media.process or media.publish, so once the Host's agreement names them at the revisions
this worker speaks, the worker reads and writes those calls itself with the SDK's frame codec; the SDK's Peer still
answers every initialize. Each media.process runs on a thread of its own, so a slow transcription holds only its own
call. A forget.request is settled on the reading thread, before any later frame is read.

Started from the cleanup-only entry, YUKI_PLUGIN_START_MODE=erasure_only, the worker answers forget.request alone."""

import json
import os
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path

from yuki_plugin_sdk import Binding, Peer, encode, read_frame

from . import Cancelled, NotSent, Refused, Unanswered, asr, inspection

# The Host methods this worker speaks and their revisions (yuki-core protocol/plugin/media/methods.json,
# aux-model/methods.json and gateway/host-preview.json).
SPOKEN = {"media.process": 1, "media.open": 1, "media.publish": 1, "llm.complete": 1, "llm.result": 1,
          "forget.request": 1}
# A media.process call needs these to be served at all; media.publish only for audio the Host cannot pass on as it is.
NEEDED = {"media.process", "media.open", "llm.complete", "llm.result"}
# The Host refuses a worker's request while 32 of its requests are unanswered (yuki-core src/host/process.rs:433).
IN_FLIGHT = 32
# The errors the Host answers before it runs anything for a request (src/host/process.rs:433-441): instance
# unavailable, and a method the base does not have. Every other error is the one a request's handling ends with.
NOT_RUN = {-32001, -32601}
# What purpose of media.process each module serves; inspect and frames are EXT-031's.
PURPOSES = {"transcript": asr.transcript, "inspect": inspection.inspect, "frames": inspection.inspect}


def protocol_stdout():
    frames = os.fdopen(os.dup(1), "wb", buffering=0)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return frames


class Wire:
    """The Host connection once agreed: frames written whole under one lock, and each request this worker sends the
    Host matched to the Host's reply by its ID. A request its asker gave up on is forgotten, and its late reply
    dropped."""

    def __init__(self, frames, allowed):
        self.frames, self.allowed, self.lock = frames, allowed, threading.Lock()
        self.waiting, self.sequence = {}, 0

    def write(self, data):
        with self.lock:
            self.frames.write(data)

    def reply(self, rpc_id, result):
        """result, through the SDK's own frame check: an answer past its limit becomes a named failure, since a frame
        over it ends the Host's session (yuki-core src/host/process.rs:378-383)."""
        try:
            data = encode({"jsonrpc": "2.0", "id": rpc_id, "result": result})
        except ValueError:
            data = encode({"jsonrpc": "2.0", "id": rpc_id, "result": {"ok": False, "error": "reply_limit"}})
        self.write(data)

    def fail(self, rpc_id, code, message):
        self.write(encode({"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}}))

    def call(self, method, params, wait, cancel=None):
        """The Host's result for one request. NotSent when the request never reached the Host's handling, Refused
        when the Host answers with any other error, Unanswered when no answer comes within wait seconds, Cancelled as
        soon as cancel is set."""
        if method not in self.allowed:
            raise NotSent(f"{method} not agreed")
        slot = [threading.Event(), None]
        with self.lock:
            if len(self.waiting) >= IN_FLIGHT:
                raise NotSent("too many requests unanswered")
            try:
                data = encode({"jsonrpc": "2.0", "id": f"media-{self.sequence + 1}", "method": method,
                               "params": params})
            except ValueError:
                raise NotSent(f"{method} past the frame limit") from None
            self.sequence += 1
            rpc_id = f"media-{self.sequence}"
            self.waiting[rpc_id] = slot
            self.frames.write(data)
        end = time.monotonic() + max(0.0, wait)
        try:
            while not slot[0].wait(min(0.05, max(0.0, end - time.monotonic()))):
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                if time.monotonic() >= end:
                    raise Unanswered(method)
        finally:
            with self.lock:
                self.waiting.pop(rpc_id, None)
        frame = slot[1]
        if isinstance(frame.get("result"), dict):
            return frame["result"]
        error = frame.get("error") if isinstance(frame.get("error"), dict) else {}
        if error.get("code") in NOT_RUN:
            raise NotSent(f"{method}: {error.get('message')}")
        raise Refused(f"{method}: {error.get('message', 'invalid reply')}")

    def answered(self, frame):
        """Whether frame answers a request of this worker's still waited for; its asker then has it."""
        with self.lock:
            slot = self.waiting.get(frame.get("id")) if type(frame.get("id")) in (str, int) else None
        if slot is None:
            return False
        slot[1] = frame
        slot[0].set()
        return True


def agreed(result, cleanup):
    """The methods the Host's agreement names at the revisions this worker speaks them. The cleanup-only entry speaks
    forget.request alone, the Host agreeing on forget.owner's methods only there (yuki-core src/host/process.rs)."""
    if not isinstance(result, dict) or result.get("host_schema_revision") != 2:
        return set()
    revisions = {m.get("name"): m.get("revision") for m in result.get("method_revisions", []) if isinstance(m, dict)}
    allowed = {name for name, revision in SPOKEN.items() if revisions.get(name) == revision}
    if cleanup:
        return allowed & {"forget.request"}
    return allowed if NEEDED <= allowed else allowed & {"forget.request"}


def handshake(binding, frames, stdin, cleanup):
    """The worker's initialize sent and the Host's answered until the Host's result arrives: the Peer, which goes on
    answering initialize, and the methods agreed. The agreement is written to stderr as one line."""
    peer = Peer(binding)
    frames.write(encode(peer.request(1, binding.offer())))
    while (raw := read_frame(stdin)) is not None:
        received = peer.receive(raw)
        if received.reply is not None:
            frames.write(encode(received.reply))
        elif received.error is not None:
            raise SystemExit(f"yuki-plugin-media: the host refused the handshake: {received.error}")
        elif received.result is not None:
            print(json.dumps({"id": received.response_id, "accepted": asdict(received.result)}), flush=True)
            return peer, agreed(json.loads(raw)["result"], cleanup)
    peer.finish()  # stdin closed with the worker's initialize unanswered: says the request is pending
    raise SystemExit("yuki-plugin-media: the host closed stdin during the handshake")


def well_formed(params):
    if not isinstance(params, dict):
        return False
    arguments = params.get("arguments")
    return (isinstance(params.get("handle"), str) and params["handle"] and isinstance(arguments, dict)
            and isinstance(arguments.get("media"), dict) and isinstance(arguments.get("purpose"), str))


def forgettable(params):
    return (isinstance(params, dict) and isinstance(params.get("key"), str) and params["key"]
            and type(params.get("watermark")) is int and params["watermark"] >= 0
            and isinstance(params.get("sources"), list) and all(type(s) is int for s in params["sources"]))


def process(wire, worker, rpc_id, params):
    handler = PURPOSES.get(params["arguments"]["purpose"])
    try:
        result = handler(wire, worker, params) if handler else {"ok": False, "error": "purpose_unavailable"}
    except Exception as error:  # a fault of this worker's own is the call's failure, never a transcript
        print(f"yuki-plugin-media: media.process failed: {type(error).__name__}", file=sys.stderr, flush=True)
        result = {"ok": False, "error": "media_failed"}
    wire.reply(rpc_id, result)


def serve(binding, frames, stdin, cleanup=False):
    peer, allowed = handshake(binding, frames, stdin, cleanup)
    wire = Wire(frames, allowed)
    worker = asr.Worker(Path.cwd(), os.environ, cleanup)
    while (raw := read_frame(stdin)) is not None:
        try:
            frame = json.loads(raw)
        except ValueError:
            frame = None
        if isinstance(frame, dict) and "method" not in frame:
            if not wire.answered(frame):
                print("yuki-plugin-media: dropped a reply nobody waits for", file=sys.stderr, flush=True)
            continue
        if not isinstance(frame, dict) or frame.get("method") not in allowed - {"media.open", "media.publish",
                                                                              "llm.complete", "llm.result"}:
            # initialize again, a malformed frame or a method nobody negotiated: the SDK's Peer answers it
            received = peer.receive(raw)
            if received.reply is not None:
                wire.write(encode(received.reply))
            continue
        rpc_id, method, params = frame.get("id"), frame["method"], frame.get("params")
        if type(rpc_id) not in (str, int):
            continue  # a notification of a method that has none
        if method == "forget.request" and forgettable(params):
            try:
                wire.reply(rpc_id, worker.forget(params))
            except Refused as error:
                wire.fail(rpc_id, -32000, str(error))
        elif method == "media.process" and well_formed(params):
            threading.Thread(target=process, args=(wire, worker, rpc_id, params), daemon=True).start()
        else:
            wire.fail(rpc_id, -32602, "invalid_params")
    worker.close()


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    frames = protocol_stdout()
    binding = Binding.from_json(json.loads(Path(argv[0]).read_bytes() if argv else os.environ["YUKI_PLUGIN_BINDING"]))
    try:
        serve(binding, frames, sys.stdin.buffer, os.environ.get("YUKI_PLUGIN_START_MODE") == "erasure_only")
    except ValueError as error:  # a frame the SDK refuses, or stdin closed with the handshake still pending
        raise SystemExit(f"yuki-plugin-media: {error}") from None


if __name__ == "__main__":
    main()
