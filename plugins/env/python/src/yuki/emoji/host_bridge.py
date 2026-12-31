"""The sticker collection as a plugin of the Rust Host.

The Host asks one private tool, ``sticker_catalog``: it hands over an original somebody sent and later what its vision
model saw in it, takes an edited message away again, asks which sticker fits, and reads or rebuilds the index. It keeps
the rest itself: who may read an original, the version of a chosen picture and its one delivery. So every action here
may be repeated, and none sends anything or asks a model. A forgotten message is acknowledged once nothing that came
from it alone is left.
"""

from __future__ import annotations

import asyncio
import os
from base64 import b64decode
from hashlib import sha256
from pathlib import Path
from typing import Any

from yuki.emoji.library import EmojiLibrary
from yuki.sandbox.client import SandboxClient
from yuki.sandbox.host_bridge import Connection
from yuki.workspace.store import WorkspaceError

TOOL = "sticker_catalog"
LARGEST = 64 * 1024 * 1024


class StickerBridge:
    def __init__(self, socket: Path) -> None:
        self.library = EmojiLibrary(SandboxClient(socket))
        # The one original on its way in. The Host sends one at a time and starts over after any failure.
        self.arriving: tuple[tuple[str, str], bytearray] | None = None
        # One change of the collection at a time, so that nothing late undoes a removal.
        self.changing = asyncio.Lock()
        # Messages taken away since this process started. The Host starts a transfer over after a restart.
        self.withdrawn: set[str] = set()

    async def call(self, params: dict[str, Any]) -> dict[str, Any]:
        args = params["arguments"]
        actions = {
            "lookup": self.lookup,
            "collect": self.collect,
            "annotate": self.annotate,
            "release": self.release,
            "select": self.select,
            "status": self.status,
            "rebuild": self.rebuild,
        }
        action = actions.get(args.get("action", "")) if params["name"] == TOOL else None
        if action is None:
            return {"ok": False, "error": "not_supported"}
        try:
            if args["action"] in {"select", "status"}:
                return {"ok": True, "data": await action(args)}
            async with self.changing:
                return {"ok": True, "data": await action(args)}
        except WorkspaceError as error:
            return {"ok": False, "error": str(error)}
        except (KeyError, TypeError, ValueError):
            return {"ok": False, "error": "sticker_index_failed"}

    async def lookup(self, args: dict[str, Any]) -> dict[str, Any]:
        asset = await self.library.known(args["sha256"], platform=args["platform"], source=self.source(args))
        return {"known": asset is not None}

    async def collect(self, args: dict[str, Any]) -> dict[str, Any]:
        key, offset, size = (args["platform"], args["sha256"]), args["offset"], args["size"]
        part = b64decode(args["bytes"], validate=True)
        if offset == 0:
            self.arriving = (key, bytearray())
        held = self.arriving[1] if self.arriving is not None and self.arriving[0] == key else None
        if held is None or len(held) != offset or not 0 < offset + len(part) <= size <= LARGEST:
            self.arriving = None
            raise WorkspaceError("sticker_transfer_failed")
        held.extend(part)
        received = len(held)
        if received < size:
            return {"received": received}
        content, self.arriving = bytes(held), None
        if sha256(content).hexdigest() != args["sha256"]:
            raise WorkspaceError("sticker_transfer_failed")
        summary = str(args.get("summary") or "").strip()
        asset = await self.library.store(
            content, platform=args["platform"], is_sticker=True, tags=(summary,) if summary else (),
            source=self.source(args),
        )
        return {"received": received, "id": asset.id}

    def source(self, args: dict[str, Any]) -> str | None:
        """The message an original came in, unless it was taken away meanwhile."""
        source = args.get("source")
        if source is None:
            return None
        if {str(source), str(source).partition(":")[0]} & self.withdrawn:
            raise WorkspaceError("sticker_source_removed")
        return str(source)

    async def release(self, args: dict[str, Any]) -> dict[str, Any]:
        sources = tuple(str(source) for source in args["sources"])
        self.withdrawn.update(sources)
        return await self.library.release(sources=sources)

    async def forget(self, events: list[int]) -> None:
        """Returns once nothing that came from these messages alone is left."""
        async with self.changing:
            self.withdrawn.update(str(event) for event in events)
            await self.library.release(events=tuple(events))

    async def annotate(self, args: dict[str, Any]) -> dict[str, Any]:
        asset = await self.library.annotate(
            args["sha256"],
            platform=args["platform"],
            description=str(args["description"]),
            tags=tuple(str(tag) for tag in args["tags"]),
            ocr_text=str(args["ocr_text"]),
        )
        return {"annotated": asset is not None}

    async def select(self, args: dict[str, Any]) -> dict[str, Any]:
        asset = await self.library.select(
            args["goal"],
            args.get("emotion") or "",
            platform=args["platform"],
            shared=bool(args.get("shared")),
        )
        if asset is None:
            return {"sticker": None}
        if asset.relative_path is None:
            raise WorkspaceError("sticker_file_missing")
        return {
            "sticker": {
                "id": asset.id,
                "path": "/workspace/" + asset.relative_path.removeprefix("/workspace/"),
                "sha256": asset.sha256,
                "mime": asset.mime_type,
                "tags": list(asset.tags),
            }
        }

    async def status(self, _args: dict[str, Any]) -> dict[str, Any]:
        return {"platforms": (await self.library.status())["platforms"]}

    async def rebuild(self, args: dict[str, Any]) -> dict[str, Any]:
        result = await self.library.rebuild(platform=args.get("platform") or None)
        return {key: result[key] for key in ("files", "assets", "errors")}


class StickerConnection(Connection):
    def __init__(self, socket: Path) -> None:
        super().__init__(socket)
        self.bridge: Any = StickerBridge(socket)

    async def reply(self, key: int | str, method: str, params: dict[str, Any]) -> None:
        if method != "forget.request":
            await super().reply(key, method, params)
            return
        frame: dict[str, Any] = {"jsonrpc": "2.0", "id": key}
        try:
            await self.bridge.forget(params["sources"])
            proof = f"stickers-released:{params['key']}:{params['watermark']}"
            frame["result"] = {"key": params["key"], "watermark": params["watermark"], "proof": proof}
        except Exception as error:  # noqa: BLE001 - no receipt while anything may be left; the Host asks again
            frame["error"] = {"code": -32010, "message": f"stickers not released: {type(error).__name__}"}
        self.send(frame)


def main() -> None:
    socket = Path(os.environ.get("YUKI_ENV_MANAGER_SOCKET") or "/nonexistent/yuki-env-manager.sock")
    asyncio.run(StickerConnection(socket).run())


if __name__ == "__main__":
    main()
