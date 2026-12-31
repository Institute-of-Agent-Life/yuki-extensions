"""The `yuki` command: personal client, ACP stdio, and management of the running Host. No model runs here."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from uuid import UUID

import httpx

from yuki.admin_api.cli import add_admin_parser, admin_command
from yuki.client_sdk.cli import add_client_parser, run_client_command
from yuki.config import Settings
from yuki.deployment_cli import (
    add_deployment_parsers,
    deployment_command,
    migrate_legacy,
    setup_command,
)
from yuki.http_environment import load_http_environment
from yuki.memory_cli import add_memory_parser, memory_command
from yuki.plugin_cli import (
    add_model_parser,
    add_plugin_parser,
    model_command,
    plugin_command,
    runtime_command,
)
from yuki.safe_errors import HTTP_CODES
from yuki.secret_cli import add_secret_parser, secret_command


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="yuki")
    commands = parser.add_subparsers(dest="command", required=True)
    add_deployment_parsers(commands)
    add_secret_parser(commands)
    add_plugin_parser(commands)
    add_model_parser(commands)
    add_memory_parser(commands)
    add_admin_parser(commands)
    add_client_parser(commands)
    from yuki.acp_adapter import add_acp_parser

    add_acp_parser(commands)
    return parser


def manage(args: argparse.Namespace) -> int:
    load_http_environment()
    settings = Settings()
    if args.command == "secret":
        return asyncio.run(secret_command(settings, args))
    if args.command == "plugin":
        return asyncio.run(plugin_command(settings, args))
    if args.command == "model":
        return asyncio.run(model_command(settings, args))
    if args.command == "runtime":
        return runtime_command(args)
    if args.command == "memory":
        return memory_command(settings, args)
    if args.command == "admin":
        if args.admin_command == "model" and args.model_action == "migrate-legacy":
            return migrate_legacy(settings, args.revision)
        return asyncio.run(admin_command(settings, args))
    return deployment_command(settings, args)


def refusal(error: httpx.HTTPStatusError) -> str:
    """The status, a code that is known, and the request ID this command sent. Nothing else of the exchange is
    shown: a message may repeat what was submitted."""
    text = f"Host 拒绝了请求（HTTP {error.response.status_code}）"
    try:
        code = error.response.json()["problem"]["code"]
    except (ValueError, KeyError, TypeError):
        code = None
    if isinstance(code, str) and code in HTTP_CODES:
        text += f"：{code}"
    try:
        text += f"；request_id {UUID(json.loads(error.request.content)['request_id'])}"
    except (ValueError, KeyError, TypeError, AttributeError):
        pass  # A read has none.
    return text


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["setup"]:
        # yuki-setup reads its own arguments, so none are parsed or changed on the way.
        try:
            return setup_command(Settings(), arguments[1:])
        except (RuntimeError, OSError) as error:
            print(error, file=sys.stderr)
            return 1
    args = build_parser().parse_args(arguments)
    if args.command == "client":
        return run_client_command(args)
    if args.command == "acp":
        from yuki.acp_adapter import run_acp_command

        return run_acp_command(args)
    try:
        return manage(args)
    except httpx.HTTPStatusError as error:
        message = refusal(error)
    except httpx.HTTPError as error:
        message = f"无法连接正在运行的 Host（{type(error).__name__}）"
    except KeyError as error:
        message = f"Host 的回应缺少字段 {error}"
    except (ValueError, RuntimeError, OSError) as error:
        message = str(error)
    print(message, file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
