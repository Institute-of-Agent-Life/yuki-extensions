"""The sticker collection as a plugin of the Rust Host.

The Host asks one private tool, ``sticker_catalog``: it hands over an original somebody sent and later what its vision
model saw in it, asks which sticker fits, and reads or rebuilds the index. It keeps the rest itself: who may read an original, the version of a chosen picture and
its one delivery. So every action here may be repeated, and none sends anything or asks a model.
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

    async def call(self, params: dict[str, Any]) -> dict[str, Any]:
        args = params["arguments"]
        actions = {
            "lookup": self.lookup,
            "collect": self.collect,
            "abandon": self.abandon,
            "annotate": self.annotate,
            "select": self.select,
            "status": self.status,
            "rebuild": self.rebuild,
        }
        action = actions.get(args.get("action", "")) if params["name"] == TOOL else None
        if action is None:
            return {"ok": False, "error": "not_supported"}
        try:
            return {"ok": True, "data": await action(args)}
        except WorkspaceError as error:
            return {"ok": False, "error": str(error)}
        except (KeyError, TypeError, ValueError):
            return {"ok": False, "error": "sticker_index_failed"}

    async def lookup(self, args: dict[str, Any]) -> dict[str, Any]:
        asset = await self.library.known(args["sha256"], platform=args["platform"])
        return {"known": asset is not None}

    async def collect(self, args: dict[str, Any]) -> dict[str, Any]:
        key, offset, size = (args["platform"], args["sha256"]), args["offset"], args["size"]
        part = b64decode(args["bytes"], validate=True)
        if offset == 0:
            self.arriving = (key, bytearray())
        held = self.arriving[1] if self.arriving is not None and self.arriving[0] == key else None
        if held is None and offset > 0 and offset + len(part) == size:
            # The last part again: its answer was lost, or this is a new process. What it made is still there.
            asset = await self.library.known(args["sha256"], platform=args["platform"])
            if asset is not None:
                return {"received": size, "id": asset.id}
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
            content, platform=args["platform"], is_sticker=True, tags=(summary,) if summary else ()
        )
        return {"received": received, "id": asset.id}

    async def abandon(self, _args: dict[str, Any]) -> dict[str, Any]:
        """The message was forgotten while its original was on the way. What was stored before is Yuki's own."""
        self.arriving = None
        return {}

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
        # A collected sticker is Yuki's own file and names nobody. What the message said about it is the Host's. One
        # still on its way goes, whoever's it is: the Host hands over again what it still wants.
        self.bridge.arriving = None
        proof = f"stickers-stateless:{params['key']}:{params['watermark']}"
        result = {"key": params["key"], "watermark": params["watermark"], "proof": proof}
        self.send({"jsonrpc": "2.0", "id": key, "result": result})


def main() -> None:
    socket = Path(os.environ.get("YUKI_ENV_MANAGER_SOCKET") or "/nonexistent/yuki-env-manager.sock")
    asyncio.run(StickerConnection(socket).run())


if __name__ == "__main__":
    main()
