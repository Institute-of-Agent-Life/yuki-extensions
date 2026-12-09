"""A Yuki plugin worker on the published Python SDK 1.4.

The Host starts the worker with its trusted binding in YUKI_PLUGIN_BINDING, or a binding file named as the first
argument, and speaks JSON-RPC over stdio. stdout carries protocol frames only: the worker keeps the real stdout for
frames and points fd 1 and sys.stdout at stderr, so a stray print or a library's log line lands in the log and can
never be read as a frame."""

import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

from yuki_plugin_sdk import Binding, Peer, encode, read_frame


def protocol_stdout():
    frames = os.fdopen(os.dup(1), "wb", buffering=0)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return frames


def serve(binding, frames, stdin):
    peer = Peer(binding)
    frames.write(encode(peer.request(1, binding.offer())))
    while (frame := read_frame(stdin)) is not None:
        received = peer.receive(frame)
        if received.reply is not None:
            frames.write(encode(received.reply))
        elif received.error is not None:
            raise SystemExit(f"yuki-plugin-template: the host refused the handshake: {received.error}")
        elif received.result is not None:
            # The agreement, as one log line on stderr.
            print(json.dumps({"id": received.response_id, "accepted": asdict(received.result)}), flush=True)
    peer.finish()


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    frames = protocol_stdout()
    binding = Binding.from_json(json.loads(Path(argv[0]).read_bytes() if argv else os.environ["YUKI_PLUGIN_BINDING"]))
    try:
        serve(binding, frames, sys.stdin.buffer)
    except ValueError as error:  # a frame the SDK refuses, or stdin closed with the handshake still pending
        raise SystemExit(f"yuki-plugin-template: {error}") from None


if __name__ == "__main__":
    main()
