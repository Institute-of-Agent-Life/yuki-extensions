"""A broken byte stream cannot be mistaken for delivery or erase a later edit."""
import asyncio
from hashlib import sha256
import json
from pathlib import Path
import tempfile
from uuid import uuid4

from tests.unit.test_terminal_environment import manager_at
from yuki.sandbox.client import SandboxClient


async def test_interrupted_transfer_and_receipt_survive_restart(tmp_path):
    payload = bytes(range(256)) * 300
    args = dict(destination="/workspace/原件.bin", size=len(payload),
                sha256=sha256(payload).hexdigest(), source_key="fixture-source")
    interrupted, complete = str(uuid4()), str(uuid4())
    manager = manager_at(tmp_path)
    manager.files.root.mkdir(exist_ok=True)
    manager.files.write(args["destination"], b"first")
    target = tmp_path / "home/workspace/原件.bin"
    with tempfile.TemporaryDirectory() as d:
        socket = Path(d) / "m"
        client = SandboxClient(socket)
        offset = 0

        async def stream(count):
            nonlocal offset
            offset += count
            return payload[offset - count:offset]

        async def no_retry(count):
            raise AssertionError("an existing receipt must not ask for new bytes")

        try:
            async with await asyncio.start_unix_server(manager.serve, socket):
                reader, writer = await asyncio.open_unix_connection(socket)
                try:
                    frame = dict(method="workspace_write", request_id=interrupted, args=args)
                    writer.write(json.dumps(frame).encode() + b"\n")
                    await writer.drain()
                    assert json.loads(await reader.readline()) == {"ready": True}
                    writer.write(payload[:99])
                    writer.write_eof()
                    failed = json.loads(await reader.readline())
                    assert failed["error"] == "source_stream_incomplete"
                    assert target.read_bytes() == b"first"
                finally:
                    writer.close()
                    await writer.wait_closed()
                result = await client.write(args, stream, request_id=complete)
                assert result["version"] == args["sha256"]
                assert target.read_bytes() == payload
                assert offset == len(payload)
        finally:
            await manager.close()

        target.write_bytes(b"later edit")
        manager = manager_at(tmp_path)
        try:
            async with await asyncio.start_unix_server(manager.serve, socket):
                assert await client.write(args, no_retry, request_id=complete) == result
                assert await client.write(args, no_retry, request_id=interrupted) == failed
                changed = dict(args, source_key="different")
                replay = await client.write(changed, no_retry, request_id=complete)
                assert replay["error"] == "idempotency_conflict"
                assert target.read_bytes() == b"later edit"
                assert not list(target.parent.glob(".yuki-write-*"))
        finally:
            await manager.close()
