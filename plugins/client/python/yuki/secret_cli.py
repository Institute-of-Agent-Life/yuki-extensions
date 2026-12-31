"""`yuki secret set`: store one person's command credential, taken from the environment."""

from __future__ import annotations

import argparse
import asyncio

from yuki.config import Settings, from_environment
from yuki.host_cli import HostRefused, operator

# Upstream's own words for its codes.
REFUSALS = {
    "invalid_name": "名称用大写英文字母开头，后接大写字母、数字或下划线。",
    "short_secret": "密钥太短，遮盖时会误删正常输出，至少需要四个字符。",
    "invalid_value": "密钥必须是单行文本。",
    "secret_owner_required": "需要当前可用的本人身份。",
    "secret_file_full": "密钥文件容量不足。",
    "secret_unavailable": "无法访问私有密钥文件。",
}


def add_secret_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    secret = subparsers.add_parser("secret", help="在服务器上为指定人物存放命令密钥")
    write = secret.add_subparsers(required=True).add_parser("set")
    write.add_argument("person_id")
    write.add_argument("name")
    write.add_argument("--from-env", required=True, help="读取该环境变量，值不要写在命令行")


async def secret_command(settings: Settings, args: argparse.Namespace) -> int:
    value = from_environment(args.from_env)
    # The Host checks the person and writes the file under the lock that forgetting a person takes.
    stored = ("privacy", "store-secret", "--", args.person_id, args.name, value)
    try:
        await asyncio.to_thread(operator, settings, *stored)
    except HostRefused as error:
        if (message := REFUSALS.get(error.code)) is None:
            raise
        raise SystemExit(message) from None
    print("密钥已保存。")
    return 0
