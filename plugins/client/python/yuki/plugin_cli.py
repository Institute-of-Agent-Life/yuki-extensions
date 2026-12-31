"""`yuki plugin` and `yuki model`, over the running Host's operator API."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

from yuki import __version__
from yuki.admin_api.client import admin_client, mutate, plugin_mutation, read
from yuki.config import CommandUnavailable, Settings
from yuki.host_cli import operator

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
    runtime = subparsers.add_parser("runtime", help="只读 Runtime / Capability / Memory 诊断")
    diagnostics = runtime.add_subparsers(dest="runtime_command", required=True)
    diagnostics.add_parser("snapshot")
    diagnostics.add_parser("memory-session")


def runtime_command(args: argparse.Namespace) -> int:
    # Upstream prints the settings its administrator may override while the Bot runs.
    raise CommandUnavailable(
        f"runtime {args.runtime_command}", "Host 没有运行时设置的覆盖层，也没有读取它们的操作"
    )


async def _local_plugin(action: str, path: Path) -> int:
    """`validate`, `test` and `docs` work on a folder, without a Host."""
    if action == "docs":
        path.mkdir(parents=True, exist_ok=True)
        target = path / "plugin-api-reference.md"
        target.write_text(
            f"# Yuki Plugin API {PLUGIN_API_VERSION}\n\n"
            "由 `yuki plugin docs` 生成。完整手册位于 `docs/plugin-development/`。\n",
            encoding="utf-8",
        )
        print(target)
        return 0
    try:
        from yuki.plugin_host.manifest import load_manifest
        from yuki_plugin_sdk.testing.contract import run_plugin_contract_tests
    except ModuleNotFoundError as error:
        raise CommandUnavailable(
            f"plugin {action}", f"没有安装 Plugin API {PLUGIN_API_VERSION} 的 SDK（缺少 {error.name}）"
        ) from None
    if action == "validate":
        manifest = load_manifest(path, yuki_version=__version__)
        print(json.dumps(manifest.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return 0
    report = await run_plugin_contract_tests(path, yuki_version=__version__)
    print(report.model_dump_json(indent=2))
    return 0 if report.passed else 1


async def plugin_command(settings: Settings, args: argparse.Namespace) -> int:
    action = str(args.plugin_command)
    if action in {"validate", "test", "docs"}:
        return await _local_plugin(action, args.path)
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


def _routes(bundle: dict[str, Any], facts: dict[str, Any]) -> dict[str, Any]:
    """The Host keeps fallback chains out of its management document, so `facts` brings the ones it uses."""

    def fallbacks(task: str, profile: str) -> list[str] | None:
        chain = facts.get(f"model_fallback:{task}", {}).get("chain", [profile])
        # Another head is the chain in use before a restart. The document's own is not known then.
        return chain[1:] if chain[0] == profile else None

    return {
        task: {
            "profile_id": profile,
            "fallback_profile_ids": fallbacks(task, profile),
            "required_capabilities": sorted(bundle["task_requirements"].get(task, [])),
        }
        for task, profile in bundle["document"]["routes"].items()
    }


THINKING_MODES = {"configurable": None, "disabled": False, "enabled": True}
# How a profile may name a value; what is printed is the value the Host uses.
INDIRECT = ("thinking_mode", "base_url_env", "model_env", "reasoning_effort_env")


def _profiles(bundle: dict[str, Any]) -> dict[str, Any]:
    if bundle.get("resolved_profiles") is None:
        raise ValueError("Host 不能解析模型档案引用的环境变量")
    fields = bundle["profile_schema"]["properties"]
    defaults = {name: field["default"] for name, field in fields.items() if "default" in field}
    shown = {}
    for name, profile in bundle["document"]["profiles"].items():
        values = {**defaults, "headers": {}, **profile, **bundle["resolved_profiles"][name], "id": name}
        if (mode := profile.get("thinking_mode")) is not None:
            values["thinking_enabled"] = THINKING_MODES[mode]
        order = [*(field for field in fields if field in values), *(key for key in values if key not in fields)]
        shown[name] = {key: values[key] for key in order if key not in INDIRECT}
    return shown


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
            if args.model_command == "routes":
                facts = await asyncio.to_thread(operator, settings, "profiles", "fallbacks")
                result = _routes(bundle, facts)
            else:
                result = _profiles(bundle)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
