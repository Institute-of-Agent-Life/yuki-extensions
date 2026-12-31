"""Per-person command credentials. Only the Manager receives the selected values.

Yuki 704dd0bb's store with its file, format and refusals unchanged. The Host owns the persons and the
messages now, so both are asked for through callables instead of read from a database.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import tempfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from yuki.workspace.artifact_lock import ArtifactRootLock

MAX_SECRET_FILE_BYTES = 256 * 1024
KEY_ALIAS = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")

type Entries = dict[str, dict[str, dict[str, str]]]
# `yuki-core operator person get`: root, family, enabled and root_enabled. Empty for an unknown person.
type Identity = Callable[[str], Awaitable[Mapping[str, Any]]]
# Whether the source is this person's own message, or a run of an automation they created.
type Authorize = Callable[[Mapping[str, Any]], Awaitable[bool]]


class SecretError(Exception):
    """A refusal safe to display. Never interpolate a supplied value."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def read_private_file(path: Path) -> bytes | None:
    """Read a private regular file of this process's owner; None when it is absent."""
    try:
        before = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise ValueError("invalid secret file")
    if os.name == "posix" and stat.S_IMODE(before.st_mode) & 0o077:
        raise ValueError("secret file is not private")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise ValueError("secret file changed during read")
        raw = stream.read(MAX_SECRET_FILE_BYTES + 1)
    if len(raw) > MAX_SECRET_FILE_BYTES:
        raise ValueError("secret file is too large")
    return raw


def _hand_over(descriptor: int, folder: Path) -> None:
    """Give a file that root made to the folder's owner. `docker exec` runs a command as root, and the Host,
    which clears forgotten people from the file, does not run as root."""
    if os.name != "posix" or os.geteuid() != 0:
        return
    owner, made = folder.stat(), os.fstat(descriptor)
    if made.st_uid != owner.st_uid:
        os.fchown(descriptor, owner.st_uid, owner.st_gid)


def _replace(path: Path, original: bytes | None, content: bytes) -> None:
    """Replace the file atomically if it still holds `original`. A new one is created 0600."""
    # Parent directories are deployment-owned; do not create arbitrary trees.
    descriptor, temporary = tempfile.mkstemp(prefix=".yuki-config-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            if original is not None:
                os.chmod(temporary, stat.S_IMODE(path.stat().st_mode))
            _hand_over(stream.fileno(), path.parent)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if read_private_file(path) != original:
            raise ValueError("secret file changed during write")
        os.replace(temporary, path)
        if os.name == "posix":
            folder = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(folder)
            finally:
                os.close(folder)
    finally:
        Path(temporary).unlink(missing_ok=True)


class CommandSecrets:
    def __init__(
        self, identity: Identity, profile_path: Path, authorize: Authorize | None = None
    ) -> None:
        self.identity, self.authorize = identity, authorize
        self.path = profile_path.with_name("command.secrets.json")
        self.lock = ArtifactRootLock(self.path.parent, ".command.secrets.lock")

    def _access[T](self, use: Callable[[Entries], T]) -> T:
        # A separate file prevents model aliases from resolving a personal key.
        try:
            descriptor = self.lock.acquire(exclusive=True)
        except OSError as exc:
            raise SecretError("secret_unavailable", "无法访问私有密钥文件。") from exc
        try:
            made, named = os.fstat(descriptor), self.lock.path.lstat()
            # Never through a link: only the lock file itself changes hands.
            if (made.st_dev, made.st_ino, made.st_nlink) == (named.st_dev, named.st_ino, 1):
                _hand_over(descriptor, self.path.parent)
            raw = read_private_file(self.path)
            entries: Entries = json.loads(raw) if raw else {}
            result = use(entries)
            data = json.dumps(entries, ensure_ascii=False, sort_keys=True).encode()
            if len(data) > MAX_SECRET_FILE_BYTES:
                raise SecretError("secret_file_full", "密钥文件容量不足。")
            if data != (raw or b"{}"):
                _replace(self.path, raw, data)
            return result
        except (ValueError, OSError):
            # Not chained: a decoding error keeps the whole file in its `doc`.
            raise SecretError("secret_unavailable", "无法访问私有密钥文件。") from None
        finally:
            self.lock.release(descriptor)

    def contains_value(self, text: str) -> bool:
        """Check publication without giving the caller a private value or its owner."""
        raw = read_private_file(self.path)
        entries: Entries = json.loads(raw) if raw else {}
        return any(item["value"] in text for owner in entries.values() for item in owner.values())

    async def _owners(self, person: str) -> tuple[str, ...]:
        found = await self.identity(person)
        if not (found.get("enabled") and found.get("root_enabled")):
            raise SecretError("secret_owner_required", "需要当前可用的本人身份。")
        root = found["root"]
        return (root, *(member for member in found["family"] if member != root))

    async def store(self, person: str, name: str, value: str) -> None:
        if not KEY_ALIAS.fullmatch(name) or name in {
            "YUKI_JOB_ID",
            "YUKI_WORK_ID",
            "YUKI_STEP_LABEL",
        }:
            raise SecretError(
                "invalid_name", "名称用大写英文字母开头，后接大写字母、数字或下划线。"
            )
        if len(value.strip()) < 4:
            raise SecretError("short_secret", "密钥太短，遮盖时会误删正常输出，至少需要四个字符。")
        if any(c in value for c in "\x00\r\n"):
            raise SecretError("invalid_value", "密钥必须是单行文本。")
        owners = await self._owners(person)

        def write(entries: Entries) -> None:
            for owner in owners:
                entries.get(owner, {}).pop(name, None)
            entries.setdefault(owners[0], {})[name] = {"value": value}

        await asyncio.to_thread(self._access, write)

    async def remove(self, person: str, name: str) -> bool:
        owners = await self._owners(person)

        def erase(entries: Entries) -> bool:
            removed = False
            for owner in owners:
                if entries.get(owner, {}).pop(name, None):
                    removed = True
            return removed

        return await asyncio.to_thread(self._access, erase)

    async def forget(self, owners: tuple[str, ...]) -> None:
        def erase(entries: Entries) -> None:
            for owner in owners:
                entries.pop(owner, None)

        if self.path.exists():
            await asyncio.to_thread(self._access, erase)

    async def names(self, person: str) -> dict[str, str]:
        owners = await self._owners(person)
        return await asyncio.to_thread(
            self._access,
            lambda entries: {
                name: item.get("last_use", "未使用")
                for owner in reversed(owners)
                for name, item in entries.get(owner, {}).items()
            },
        )

    async def for_command(self, source: dict[str, Any], names: Sequence[str]) -> dict[str, str]:
        person = source.get("actor_person_id")
        if not person or any(
            source.get(field)
            for field in (
                "plugin_id",
                "parent_work_id",
                "worker",
                "delegation_id",
                "observation_id",
            )
        ):
            raise SecretError("secret_owner_required", "只有本人发起的任务可以使用密钥。")
        if self.authorize is None or not await self.authorize(source):
            raise SecretError("secret_owner_required", "需要本人消息或本人创建的定时安排。")
        owners = await self._owners(person)

        def resolve(entries: Entries) -> dict[str, str]:
            selected = {}
            for name in names:
                matches = [entries[o][name] for o in owners if name in entries.get(o, {})]
                if not matches:
                    raise SecretError("secret_missing", f"找不到本人密钥 {name}，命令没有执行。")
                if len(matches) > 1:
                    raise SecretError("secret_ambiguous", f"合并后有同名密钥 {name}，请重新设置。")
                selected[name] = matches[0]
            now = datetime.now(UTC).isoformat(timespec="seconds")
            for item in selected.values():
                item["last_use"] = now
            return {name: item["value"] for name, item in selected.items()}

        return await asyncio.to_thread(self._access, resolve)
