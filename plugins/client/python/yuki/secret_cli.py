"""`yuki secret set`: store one person's command credential, taken from the environment."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from yuki.config import CommandUnavailable, Settings, from_environment
from yuki.host_cli import HostRefused, operator


def add_secret_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    secret = subparsers.add_parser("secret", help="在服务器上为指定人物存放命令密钥")
    write = secret.add_subparsers(required=True).add_parser("set")
    write.add_argument("person_id")
    write.add_argument("name")
    write.add_argument("--from-env", required=True, help="读取该环境变量，值不要写在命令行")


async def secret_command(settings: Settings, args: argparse.Namespace) -> int:
    try:
        from yuki.sandbox.command_secrets import CommandSecrets, SecretError
    except ModuleNotFoundError as error:
        if (error.name or "").partition(".")[0] != "yuki":
            raise
        raise CommandUnavailable("secret set", "没有安装 yuki 的 env 包") from None
    value = from_environment(args.from_env)

    async def identity(person: str) -> Mapping[str, Any]:
        try:
            return await asyncio.to_thread(operator, settings, "person", "get", "--", person)
        except HostRefused as error:
            if "no rows returned" in str(error):
                return {}
            raise

    # The Host clears forgotten people from this file, so it says which file that is.
    held = await asyncio.to_thread(operator, settings, "privacy", "command-secrets")
    try:
        store = CommandSecrets(identity, Path(held["file"]))
        await store.store(args.person_id, args.name, value)
    except SecretError as error:
        raise SystemExit(str(error)) from None
    # The person may have been forgotten while the value was being written.
    held = await asyncio.to_thread(operator, settings, "privacy", "command-secrets")
    if not held["cleared"]:
        raise RuntimeError("密钥已写入，但 Host 还不能清除已遗忘人物的密钥；它会继续重试")
    print("密钥已保存。")
    return 0
