"""`yuki plugin` and `yuki model`, over the running Host's operator API."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from yuki.admin_api.client import admin_client, mutate, plugin_mutation, read
from yuki.config import CommandUnavailable, Settings

PLUGIN_API_VERSION = "10.0"
STAT_FIELDS = (
    "invocations",
    "successes",
    "failures",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cached_prompt_tokens",
    "cache_creation_input_tokens",
    "cache_creation_5m_input_tokens",
    "cache_creation_1h_input_tokens",
    "unknown_usage",
    "average_latency_seconds",
)
STAT_TASKS = (
    "chat_agent",
    "memory_self_reflection",
    "memory_dream",
    "plugin_agent_session",
    "image_generation",
)


def add_plugin_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    plugin = subparsers.add_parser(
        "plugin", help=f"管理本地可信 Plugin API {PLUGIN_API_VERSION} 插件"
    )
    commands = plugin.add_subparsers(dest="plugin_command", required=True)
    commands.add_parser("list")
    commands.add_parser("discover")
    for name in ("inspect", "permissions", "approve", "enable", "disable", "doctor"):
        parser = commands.add_parser(name)
        parser.add_argument("plugin_id")
        if name == "approve":
            parser.add_argument("--permission", action="append", default=[])
    for name in ("validate", "docs", "test"):
        commands.add_parser(name).add_argument("path", type=Path)
    configuration = commands.add_parser("configuration")
    configuration.add_argument("plugin_id")
    configuration.add_argument("--scope", choices=("global", "user", "group"), default="global")
    configuration.add_argument("--owner")
    configure = commands.add_parser("configure")
    configure.add_argument("plugin_id")
    configure.add_argument("file", type=Path, help="含 scope_type、owner_id 与 values 的 JSON 文件")
    configure.add_argument("--revision", type=int, required=True)
    configure.add_argument("--request-id")
    observe = commands.add_parser("observe")
    observe.add_argument("plugin_id")
    observe.add_argument("--cursor")
    observe.add_argument("--limit", type=int, default=10)
    retry = commands.add_parser("retry-outbox")
    retry.add_argument("id", type=int)
    retry.add_argument("--revision", type=int, required=True)
    retry.add_argument("--request-id")


def add_model_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    model = subparsers.add_parser("model", help="检查模型档案、路由和调用统计")
    commands = model.add_subparsers(dest="model_command", required=True)
    for name in ("routes", "profiles", "stats"):
        commands.add_parser(name)


async def plugin_command(settings: Settings, args: argparse.Namespace) -> int:
    action = str(args.plugin_command)
    if action in {"validate", "test", "docs"}:
        raise CommandUnavailable(
            f"plugin {action}", "Host 没有可供命令行调用的插件清单校验与契约测试"
        )
    async with admin_client(settings) as client:
        if action == "list":
            result = await read(client, "plugins")
        elif action in {"inspect", "permissions"}:
            result = await read(client, f"plugins/{args.plugin_id}")
        elif action == "configuration":
            result = await read(
                client,
                f"plugins/{args.plugin_id}/configuration",
                **{"scope_type": args.scope, **({"owner_id": args.owner} if args.owner else {})},
            )
        elif action == "configure":
            result = await mutate(
                client,
                f"plugins/{args.plugin_id}/configuration",
                args.revision,
                request_id=args.request_id,
                **json.loads(args.file.read_text(encoding="utf-8")),
            )
        elif action == "observe":
            result = await read(
                client,
                f"plugins/{args.plugin_id}/observe",
                **{"limit": args.limit, **({"cursor": args.cursor} if args.cursor else {})},
            )
        elif action == "retry-outbox":
            result = await mutate(
                client,
                f"plugin-outbox/{args.id}/retry",
                args.revision,
                request_id=args.request_id,
            )
        else:
            identity = "yuki" if action == "discover" else str(args.plugin_id)
            result = await plugin_mutation(
                client,
                identity,
                action,
                permissions=list(args.permission) if action == "approve" else None,
            )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0


def _routes(bundle: dict[str, Any]) -> dict[str, Any]:
    return {
        task: {
            "profile_id": profile,
            # The Host keeps fallback chains out of its management document.
            "fallback_profile_ids": None,
            "required_capabilities": sorted(bundle["task_requirements"].get(task, [])),
        }
        for task, profile in bundle["document"]["routes"].items()
    }


def _profiles(bundle: dict[str, Any]) -> dict[str, Any]:
    fields = bundle["profile_schema"]["properties"]
    defaults = {name: field["default"] for name, field in fields.items() if "default" in field}
    resolved = bundle.get("resolved_profiles") or {}
    return {
        name: {"id": name, **defaults, **profile, **resolved.get(name, {})}
        for name, profile in bundle["document"]["profiles"].items()
    }


def _stats(data: dict[str, Any]) -> dict[str, Any]:
    def counts(row: dict[str, Any]) -> dict[str, Any]:
        return {field: row.get(field, 0) for field in STAT_FIELDS}

    groups = {group["task"]: group["stats"] for group in data["groups"]}
    # Tasks upstream does not name still reach the total, so they are listed too.
    tasks = (*STAT_TASKS, *(task for task in groups if task not in STAT_TASKS))
    return {**{task: counts(groups.get(task, {})) for task in tasks}, "all": counts(data["summary"])}


async def model_command(settings: Settings, args: argparse.Namespace) -> int:
    async with admin_client(settings) as client:
        if args.model_command == "stats":
            result = _stats(
                await read(client, "models/stats", range="all", timezone="UTC", group_by="task")
            )
        else:
            bundle = await read(client, "models")
            if not bundle.get("valid"):
                raise ValueError("Host 的模型档案无效")
            result = _routes(bundle) if args.model_command == "routes" else _profiles(bundle)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
