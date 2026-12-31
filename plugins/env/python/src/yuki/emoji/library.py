"""Yuki's sticker collection: ordinary files in her workspace, and the index beside them.

The files, their tags and the index are upstream's, kept by the Manager's ``sticker_index``. This side only names a new
original, hands it over and asks the index. It pays for nothing: a new sticker has the words the platform gave it, and
whatever tags Yuki writes later. A collected sticker keeps the messages it came from and goes with the last of them.
"""

from __future__ import annotations

import io
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

from yuki.emoji.media import extension, header_facts, media_facts
from yuki.emoji.models import EmojiAsset
from yuki.sandbox.client import SandboxClient
from yuki.workspace.store import WorkspaceError

UNCERTAIN = "file_mutation_unknown_read_current_version"


def _header(stream: Any) -> dict[str, Any]:
    try:
        facts = header_facts(stream)
    except ImportError:
        # Pillow only adds the size; the format is in the file's first bytes.
        facts = media_facts(stream, inspect_pixels=False)
    return facts or {"image_format": "BIN", "mime_type": "application/octet-stream"}


def _naming_facts(path: Path) -> dict[str, Any]:
    with path.open("rb") as stream:
        return _header(stream)


class EmojiLibrary:
    def __init__(self, sandbox: SandboxClient) -> None:
        self.sandbox = sandbox

    async def _index(self, command: str, **arguments: Any) -> dict[str, Any]:
        result = await self.sandbox.execute(
            "sticker_index", {"command": command, **arguments}, request_id=str(uuid4())
        )
        if result.get("error"):
            raise WorkspaceError(str(result["error"]))
        return result

    async def known(
        self, digest: str, *, platform: str, is_sticker: bool = True, source: str | None = None
    ) -> EmojiAsset | None:
        """The collected original with these bytes, now marked as a sticker if it was only a saved picture, and
        as having come from this message too unless it is Yuki's own file."""
        previous = await self._index("lookup", platform=platform, digest=digest)
        if previous["asset"] is None:
            return None
        if source is not None or is_sticker and not previous["asset"].get("is_sticker"):
            previous = await self._index(
                "catalog", platform=platform, path=previous["asset"]["relative_path"], is_sticker=is_sticker,
                source=source,
            )
        return EmojiAsset.model_validate(previous["asset"])

    async def annotate(
        self, digest: str, *, platform: str, description: str, tags: tuple[str, ...], ocr_text: str
    ) -> EmojiAsset | None:
        """Write down what the Host's vision model saw. A sticker deleted meanwhile stays deleted."""
        found = await self._index("lookup", platform=platform, digest=digest)
        if found["asset"] is None:
            return None
        result = await self._index(
            "annotate", asset=found["asset"], description=description, tags=list(tags), ocr_text=ocr_text
        )
        return EmojiAsset.model_validate(result["asset"])

    async def store(
        self, content: bytes, *, platform: str, is_sticker: bool = False, tags: tuple[str, ...] = (),
        source: str | None = None,
    ) -> EmojiAsset:
        """Keep one original under its digest. The same bytes again change nothing but the sticker mark."""
        digest = sha256(content).hexdigest()
        previous = await self.known(digest, platform=platform, is_sticker=is_sticker, source=source)
        if previous is not None:
            return previous
        facts = _header(io.BytesIO(content))
        destination = f"stickers/{platform}/files/{digest}.{extension(facts['image_format'])}"
        stream = io.BytesIO(content)

        async def read(wanted: int) -> bytes:
            return stream.read(wanted)

        # The name says what the bytes are, so writing them again after a lost answer is the same write.
        written = await self.sandbox.write(
            {
                "source_key": f"sticker:{platform}:{digest}",
                "destination": destination,
                "size": len(content),
                "sha256": digest,
            },
            read,
            request_id=str(uuid4()),
        )
        if written.get("error") and not written.get("uncertain"):
            raise WorkspaceError(str(written["error"]))
        try:
            result = await self._index(
                "catalog", platform=platform, path=destination, tags=list(tags), is_sticker=is_sticker, source=source
            )
        except WorkspaceError:
            if written.get("uncertain"):
                raise WorkspaceError(UNCERTAIN) from None
            raise
        return EmojiAsset.model_validate(result["asset"])

    async def release(self, *, events: tuple[int, ...] = (), sources: tuple[str, ...] = ()) -> dict[str, Any]:
        """Take forgotten or edited messages away; a sticker left with none is deleted with its words."""
        return await self._index("release", events=list(events), sources=list(sources))

    async def status(self) -> dict[str, Any]:
        return await self._index("status")

    async def rebuild(self, *, platform: str | None = None) -> dict[str, Any]:
        return await self._index("rebuild", platform=platform)

    async def search(self, query: str, *, platform: str, limit: int = 20) -> tuple[EmojiAsset, ...]:
        result = await self._index("search", platform=platform, query=query, limit=limit)
        while result.get("needs_build"):
            await self.rebuild(platform=platform)
            result = await self._index("search", platform=platform, query=query, limit=limit)
        return tuple(EmojiAsset.model_validate(item) for item in result["items"])

    async def select(
        self, goal: str, emotion: str = "", *, platform: str, shared: bool = False
    ) -> EmojiAsset | None:
        """Best match in the platform's catalog; a shared route reads every catalog's pictures."""
        query = " ".join((goal, emotion))
        if not shared:
            candidates = await self.search(query, platform=platform, limit=1)
            return candidates[0] if candidates else None
        result = await self._index("search_shared", query=query, limit=1)
        while result.get("needs_build"):
            await self.rebuild(platform=result["platform"])
            result = await self._index("search_shared", query=query, limit=1)
        return EmojiAsset.model_validate(result["items"][0]) if result["items"] else None
