"""The environment's tools as a plugin of the Rust Host.

One Host ``tool.call`` becomes one request to the Manager through the original client. The call's handle is the
Manager's request ID, so an interrupted call is looked up under it and never sent twice. An answer that was lost is
returned as a JSON-RPC error, which the Host records as an unknown outcome.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from base64 import b64decode, b64encode
from collections.abc import Awaitable, Callable
from hashlib import sha256
from pathlib import Path
from typing import Any

from yuki.sandbox.client import SandboxClient

Ask = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]

# The Host closes the connection on a frame over 65536 bytes; the rest is for the envelope.
RESULT_BYTES = 60000
# media.open and media.publish carry this many raw bytes at a time.
MEDIA_PART = 16384
IMAGE_SUFFIX = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}
# Bookkeeping of the original client that says nothing to the model.
CLIENT_ONLY = frozenset({"retryable", "uncertain", "error", "completion", "manager"})
MESSAGES = {
    "sandbox_unavailable": "Yuki 的环境暂时连不上，本次没有执行",
    "environment_unavailable": "Yuki 的环境没有就绪，本次没有执行",
    "environment_replaced": "Yuki 的环境刚换过，本次没有执行；可以重新执行",
    "run_not_found": "没有这个命令 id；用 run_command 返回的 id",
    "secret_owner_required": "密钥只由 Yuki 自己交给环境，本次没有执行",
    "path_outside_workspace": "Yuki 环境里文件工具只读写 /workspace 下的路径（可写相对路径）；"
    "其他目录的文件先用 run_command 复制到 /workspace",
}
UNREACHED = frozenset({"sandbox_unavailable", "environment_unavailable"})
UNREACHED_MESSAGES = {
    "terminal_read": "这次读取没有结果，不代表原命令失败",
    "terminal_control": "控制没有执行",
}


class HostRefused(ValueError):
    """The Host denied a callback: the call lost its Work, its grant or its source."""


class OutcomeUnknown(Exception):
    """The Manager may have acted, and nothing says whether it did."""


def failed(error: str, message: str = "", **data: Any) -> dict[str, Any]:
    text = message or MESSAGES.get(error, "")
    if text:
        data["message"] = text
    return {"ok": False, "error": error, **({"data": data} if data else {})}


def encoded(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


def shorten_output(data: dict[str, Any], excess: int) -> None:
    """Cut a terminal page short and move ``next_cursor``, a byte position, back to the cut."""
    output = data["output"]
    low, high = 0, len(output)
    room = encoded(output) - excess
    while low < high:
        middle = (low + high + 1) // 2
        if encoded(output[:middle]) <= room:
            low = middle
        else:
            high = middle - 1
    kept = output[:low]
    # A replacement character stands for bytes of unknown number: the page ends before it, so the position is exact.
    exact = kept.partition("\ufffd")[0]
    data["truncated"] = True
    if exact:
        data["output"] = exact
        if type(data.get("cursor")) is int:
            data["next_cursor"] = data["cursor"] + len(exact.encode())
    else:
        # Binary output from its first byte: the page cannot be resumed inside, and says what it lost.
        data.update(output=kept, output_lost=True)


def fit(data: dict[str, Any]) -> dict[str, Any]:
    """The answer, shortened to what one Host frame holds. What was left out is named."""
    data = dict(data)
    while (excess := encoded(data) - RESULT_BYTES) > 0:
        if encoded(data.get("output", "")) > excess + 64:
            shorten_output(data, excess + 64)
            continue
        rest = (k for k in data if k not in {"omitted", "output"})
        key = max(rest, key=lambda k: encoded(data[k]), default=None)
        if key is None:
            return {"omitted": "all"}
        value = data[key]
        if isinstance(value, str) and len(value) > 1:
            data[key] = value[: max(1, len(value) // 2)]
            data["truncated"] = True
        elif isinstance(value, list) and len(value) > 1:
            kept = value[: len(value) // 2]
            data[key] = kept
            before = data.get("omitted") or {}
            data["omitted"] = {**before, key: before.get(key, 0) + len(value) - len(kept)}
        else:
            del data[key]
            data["omitted"] = {**(data.get("omitted") or {}), key: 1}
    return data


class Bridge:
    """The Host's calls on one side, the Manager's socket on the other."""

    def __init__(self, socket: Path, ask: Ask) -> None:
        self.client = SandboxClient(socket)
        self.ask = ask

    async def call(self, params: dict[str, Any]) -> dict[str, Any]:
        name, args, handle = params["name"], params["arguments"], params["handle"]
        if "device_id" in args or "to_device" in args:
            # The Host itself runs a call on a computer connected to it; one that comes here has none.
            refused = {"admitted": False} if name == "terminal_exec" else {}
            return failed("device_offline", "这台电脑不在线，本次没有执行", **refused)
        if name in {"terminal_exec", "terminal_read", "terminal_control"}:
            return await self.terminal(name, args, handle)
        if name in {"computer_action", "browser_action"}:
            return await self.screen(name, args, handle)
        if name == "workspace_copy":
            return await self.copy(args, handle)
        if name == "environment_status":
            return self.answer(await self.client.execute(name, {}, request_id=handle))
        return failed("not_supported")

    def answer(self, result: dict[str, Any]) -> dict[str, Any]:
        if result.get("uncertain") or (result.get("error") and result.get("status") == "unknown"):
            raise OutcomeUnknown(str(result.get("error") or "outcome_unknown"))
        data = {key: value for key, value in result.items() if value is not None and key not in CLIENT_ONLY}
        error = result.get("error")
        if error:
            return failed(str(error), str(data.pop("message", "")), **fit(data))
        return {"ok": True, "data": fit(data)}

    async def terminal(self, name: str, args: dict[str, Any], handle: str) -> dict[str, Any]:
        if args.get("secrets"):
            # The Host resolves a person's secrets and sends such a command to the Manager itself.
            return failed("secret_owner_required", admitted=False)
        try:
            scope = await self.ask("terminal.scope", {"handle": handle})
        except HostRefused:
            return failed("permission_denied", "这个命令不属于当前任务，本次没有执行", admitted=False)
        if name != "terminal_exec":
            result = await self.client.execute(name, args, request_id=handle)
            if result.get("error") in UNREACHED and not result.get("message"):
                # What failed is this look or this control, not the command it is about.
                result = {**result, "message": UNREACHED_MESSAGES[name]}
            return self.answer(result)
        if scope["mode"] == "reconcile":
            result = await self.client.recover_command(handle)
        elif not await self.reachable():
            # Known before anything is sent, so this is a refusal and not a lost answer.
            return failed("sandbox_unavailable", admitted=False)
        else:
            # What becomes of the command when its Work ends is the Host's to keep, not the Manager's.
            # The Host's name for the Manager it means is no argument of the command either.
            wire = {key: value for key, value in args.items() if key not in {"on_finish", "manager"}}
            # A command of a turn without a Work is scoped to its execution, which is no Work ID.
            work = scope["work_id"] if scope["work_id"] != scope.get("execution") else None
            source = {"work_id": work} if work else None
            result = await self.client.execute(
                name, wire, request_id=handle, source=source, manager=args.get("manager")
            )
        if result.get("run_id"):
            try:
                await self.ask("terminal.bind", {"handle": handle, "request_id": handle, "run_id": result["run_id"]})
            except HostRefused:
                raise OutcomeUnknown("run_not_bound") from None
        answer = self.answer(result)
        if result.get("manager") and "data" in answer:
            # The Host asks whoever really has the run.
            answer["data"]["manager"] = result["manager"]
        return answer

    async def reachable(self) -> bool:
        try:
            _, writer = await asyncio.open_unix_connection(str(self.client.socket))
        except OSError:
            return False
        writer.close()
        return True

    async def screen(self, name: str, args: dict[str, Any], handle: str) -> dict[str, Any]:
        result = await self.client.execute(name, args, request_id=handle)
        image = result.pop("image", None)
        if not result.get("error") and isinstance(image, dict):
            # A delivered input stays a fact even when its picture cannot be handed over.
            try:
                result["images"] = [await self.publish(image, handle)]
            except (KeyError, ValueError):
                result["media_error"] = "image_unavailable"
        return self.answer(result)

    async def publish(self, image: dict[str, Any], handle: str) -> dict[str, Any]:
        data, mime = b64decode(image["base64"]), image["media_type"]
        whole = {
            "handle": handle,
            "key": "screen",
            "filename": "screen." + IMAGE_SUFFIX.get(mime, "bin"),
            "kind": "image",
            "mime": mime,
            "digest": sha256(data).hexdigest(),
            "size": len(data),
        }
        stored: dict[str, Any] = {}
        for offset in range(0, len(data), MEDIA_PART):
            part = b64encode(data[offset : offset + MEDIA_PART]).decode()
            stored = await self.ask("media.publish", {**whole, "offset": offset, "bytes": part})
        if not stored.get("complete"):
            raise ValueError("image_incomplete")
        return {"artifact_id": stored["artifact_id"], "version": stored["version"]}

    async def copy(self, args: dict[str, Any], handle: str) -> dict[str, Any]:
        """Copy one original file byte for byte; its receipt is read before any source."""
        place = {"source_key": args["source_key"], "destination": args["destination"]}
        if "media" not in args:
            wire = {**place, "path": args["path"], "expected_version": None}
            return self.answer(await self.client.execute("workspace_copy", wire, request_id=handle))
        prior = await self.client.execute("workspace_copy_result", place, request_id=handle)
        if prior.get("found"):
            return self.answer(prior["result"])
        if prior.get("error"):
            return self.answer(prior)

        async def part(offset: int) -> dict[str, Any]:
            return await self.ask("media.open", {"handle": handle, "offset": offset, "length": MEDIA_PART})

        try:
            first = await part(0)
        except HostRefused:
            return failed("artifact_unavailable", "这个文件现在读不到，未复制")
        unsent, read = bytearray(b64decode(first["bytes"])), len(b64decode(first["bytes"]))

        async def stream(wanted: int) -> bytes:
            nonlocal read
            while len(unsent) < wanted:
                following = await part(read)
                data = b64decode(following["bytes"])
                if following["version"] != first["version"] or not data:
                    raise ValueError("source_changed")
                unsent.extend(data)
                read += len(data)
            data = bytes(unsent[:wanted])
            del unsent[:wanted]
            return data

        wire = {**place, "size": first["total"], "sha256": first["version"]}
        return self.answer(await self.client.write(wire, stream, request_id=handle))


class Connection:
    """This process's side of the plugin wire: JSON lines on standard input and output."""

    def __init__(self, socket: Path) -> None:
        self.bridge = Bridge(socket, self.ask)
        self.calls: Any = None
        self.waiting: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self.sequence = 1

    def send(self, frame: dict[str, Any]) -> None:
        from yuki_plugin_sdk.connection import encode

        sys.stdout.buffer.write(encode(frame))
        sys.stdout.buffer.flush()

    async def ask(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.sequence += 1
        key = self.sequence
        try:
            frame = self.calls.request(key, method, params)
        except ValueError as error:
            raise HostRefused(method) from error
        self.waiting[key] = asyncio.get_running_loop().create_future()
        self.send(frame)
        answer = await self.waiting[key]
        if "error" in answer:
            raise HostRefused(method)
        result: dict[str, Any] = answer["result"]
        return result

    async def reply(self, key: int | str, method: str, params: dict[str, Any]) -> None:
        frame: dict[str, Any] = {"jsonrpc": "2.0", "id": key}
        try:
            if method == "forget.request":
                # Nothing of a person is kept here: no file, no result, no secret. The one computer is shared, and
                # its files are not any single person's.
                proof = f"env-bridge-stateless:{params['key']}:{params['watermark']}"
                frame["result"] = {"key": params["key"], "watermark": params["watermark"], "proof": proof}
            else:
                frame["result"] = await self.bridge.call(params)
        except OutcomeUnknown as error:
            frame["error"] = {"code": -32010, "message": f"{error}: 结果未知，可能已经生效；不要重复执行，先核对"}
        except Exception as error:  # noqa: BLE001 - whatever broke, the Manager may have acted
            frame["error"] = {"code": -32010, "message": f"environment bridge failed: {type(error).__name__}"}
        self.send(frame)

    async def run(self) -> None:
        from yuki_plugin_sdk.connection import META, Binding, Peer
        from yuki_plugin_sdk.host import Calls

        reader = asyncio.StreamReader(limit=META["max_frame_bytes"] + 2)
        loop = asyncio.get_running_loop()
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
        binding = Binding.from_json(json.loads(os.environ["YUKI_PLUGIN_BINDING"]))
        peer = Peer(binding)
        self.send(peer.request(1, binding.offer()))
        line = await reader.readline()
        accepted = peer.receive(line)
        if accepted.error is not None:
            raise SystemExit("the Host refused this plugin")
        self.calls = Calls(json.loads(line)["result"])
        running: set[asyncio.Task[None]] = set()
        while line := await reader.readline():
            frame = json.loads(line)
            kind, method, body = self.calls.receive(frame)
            if kind == "response":
                self.waiting.pop(frame["id"]).set_result(body)
            elif kind == "call":
                task = asyncio.create_task(self.reply(frame["id"], method, body))
                running.add(task)
                task.add_done_callback(running.discard)
        # The Host is gone. What the Manager was already given goes on there, under its original request ID.
        for task in running:
            task.cancel()


def main() -> None:
    # Without a configured Manager every call is answered as unavailable; the Host stays up.
    socket = Path(os.environ.get("YUKI_ENV_MANAGER_SOCKET") or "/nonexistent/yuki-env-manager.sock")
    asyncio.run(Connection(socket).run())


if __name__ == "__main__":
    main()
