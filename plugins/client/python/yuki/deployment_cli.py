"""Deployment commands: the data directory, the gateway contract, the setup program and legacy models."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from yuki.config import CommandUnavailable, Settings
from yuki.host_cli import CoreFailed, HostRefused, control, core

SNOWLUMA_PROVIDER_ID = "snowluma"
# (action, effect, provider capability, required parameters) of every OneBot call the Host makes itself.
CORE_ONEBOT_ACTIONS = (
    ("send_private_msg", "send", "send_private", ("user_id", "message")),
    ("send_group_msg", "send", "send_group", ("group_id", "message")),
    ("get_group_member_info", "read", "group_member_probe", ("group_id", "user_id")),
    ("get_image", "read", "media_fetch", ("file",)),
    ("get_forward_msg", "read", "forward_read", ("id",)),
    ("get_group_msg_history", "read", "message_history", ("group_id", "count")),
    ("get_friend_msg_history", "read", "message_history", ("user_id", "count")),
)


def add_deployment_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    initialize = subparsers.add_parser("init-db", help="初始化或迁移 Host 的数据目录")
    initialize.add_argument("--character-name", help="明确初始化当前角色名称；已有角色保持原样")
    render = subparsers.add_parser("render-snowluma-config", help="合并 SnowLuma OneBot 配置")
    render.add_argument("--output", type=Path, required=True)
    runtime = subparsers.add_parser(
        "render-snowluma-runtime", help="写入 SnowLuma 只读生命周期运行时脚本"
    )
    runtime.add_argument("--output", type=Path, required=True)
    gateway = subparsers.add_parser("gateway", help="检查 QQ Gateway Provider 契约")
    doctor = gateway.add_subparsers(dest="gateway_command", required=True).add_parser(
        "doctor", help="输出只读、无敏感信息的 OneBot 核心契约"
    )
    doctor.add_argument("--provider", choices=(SNOWLUMA_PROVIDER_ID,), required=True)
    # `setup` never reaches this parser; it is listed here for `yuki --help`.
    subparsers.add_parser("setup", help="交互配置版本化 Docker 部署（由 yuki-setup 执行）")


def deployment_command(settings: Settings, args: argparse.Namespace) -> int:
    if args.command == "init-db":
        return _initialize(settings, args.character_name)
    if args.command == "gateway":
        print(json.dumps(_gateway_contract(), ensure_ascii=False, indent=2))
        return 0
    if args.command == "render-snowluma-runtime":
        core(settings, "render-snowluma-runtime", f"--output={args.output}")
        return 0
    # The token stays in the child's environment, where yuki-core reads it.
    environment = dict(os.environ)
    if (token := settings.optional("ONEBOT_ACCESS_TOKEN")) is not None:
        environment["ONEBOT_ACCESS_TOKEN"] = token
    core(settings, "render-snowluma-config", f"--output={args.output}", environment=environment)
    return 0


def _gateway_contract() -> dict[str, Any]:
    return {
        "provider_id": SNOWLUMA_PROVIDER_ID,
        "protocol": "onebot_v11",
        "reverse_ws_paths": ["/onebot/v11/snowluma/ws"],
        "core_actions": [
            {
                "action": action,
                "effect": effect,
                "provider_capability": capability,
                "required_parameters": list(parameters),
            }
            for action, effect, capability, parameters in CORE_ONEBOT_ACTIONS
        ],
        "contract_status": "declared",
        "live_probe": "not_run",
        "provider_private_actions": "not_guaranteed",
    }


# ---------------------------------------------------------------- init-db


def _initialize(settings: Settings, name: str | None) -> int:
    try:
        character = control(settings, "read", "character.get", {})
    except HostRefused:
        raise
    except CoreFailed:
        character = None
    if character is None:
        data = settings.core_data
        if not any((data / item).exists() for item in ("yuki.toml", "core.sqlite")):
            # The other mode needs an embedding model, which a new deployment has not chosen yet: the core
            # would write a configuration it then refuses to load.
            print(core(settings, "init", "--memory-mode", "lexical-only").strip())
        # Only a character that has no name of its own yet takes this one.
        named = () if name is None else (f"--character-name={name}",)
        print(core(settings, "migrate", *named).strip())
        return 0
    # A running Host migrated its database when it started, and its character has a name since then.
    if name is not None:
        shown = {key: character.get(key) for key in ("id", "display_name", "revision", "avatar_revision")}
        print(json.dumps(shown, ensure_ascii=False))
    return 0


# ---------------------------------------------------------------- setup


def setup_command(settings: Settings, arguments: Sequence[str]) -> int:
    """Hand `yuki setup ...` to yuki-setup as typed. SnowLuma's switch belongs to yuki-core."""
    parser = argparse.ArgumentParser(prog="yuki setup", add_help=False)
    parser.add_argument("action", nargs="?", default="configure")
    parser.add_argument("--deployment-root", default=os.getcwd())
    parser.add_argument("--image", default="")
    parser.add_argument("--disable", action="store_true")
    # Named so that their values are not taken for the action.
    for option in ("--health-url", "--timeout", "--url"):
        parser.add_argument(option)
    args, _ = parser.parse_known_args(arguments)
    if args.action != "snowluma":
        binary = settings.get("YUKI_SETUP_BIN", "yuki-setup")
        try:
            os.execvp(binary, [binary, *arguments])  # noqa: S606
        except FileNotFoundError:
            raise RuntimeError(f"找不到 {binary}；用 YUKI_SETUP_BIN 指定它") from None
        return 0
    choice = "--disable" if args.disable else f"--image={args.image}"
    root = Path(args.deployment_root).resolve()
    core(settings, "setup", "snowluma", f"--deployment-root={root}", choice)
    print(
        "✓ 已在 .env 停用附带 SnowLuma；QQ 登录数据与凭据已保留"
        if args.disable
        else "✓ 已在 .env 启用 SnowLuma；docker compose up -d bot snowluma 后生效"
    )
    return 0


# ---------------------------------------------------------------- admin model migrate-legacy


def migrate_legacy(settings: Settings, revision: int | None) -> int:
    """Import a stopped legacy installation's model settings into a new directory beside them."""
    try:
        result = _import_models(settings, revision)
    except CoreFailed as error:
        result = {"ok": False, "error_category": error.reason}
    except (ValueError, OSError):
        result = {"ok": False, "error_category": "operation_unavailable"}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") is True else 1


def _import_models(settings: Settings, revision: int | None) -> dict[str, Any]:
    profile = Path(settings.get("MODEL_PROFILES_FILE", "webui-config/model_profiles.toml")).absolute()
    url = settings.get("DATABASE_URL", "sqlite+aiosqlite:///./data/yuki.db")
    scheme, _, database = url.partition(":///")
    if scheme not in {"sqlite", "sqlite+aiosqlite"} or not database:
        return {"ok": False, "error_category": "unsupported_legacy_database"}
    destination = profile.with_name("yuki-core-models")
    # yuki-core takes the old process environment as a file. It holds keys, so it is private and temporary.
    capture = profile.with_name(".yuki-core-models.environment.json")
    resume = destination.exists() and capture.exists()
    if destination.exists() and not resume:
        return {"ok": False, "error_category": "destination_exists", "destination": str(destination)}
    if not resume:
        capture.unlink(missing_ok=True)
        ambient = {k: v for k, v in os.environ.items() if k != "YUKI_CONTROL_CREDENTIAL"}
        with os.fdopen(os.open(capture, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as file:
            json.dump(ambient, file)
    arguments = [
        "import-models",
        f"--profile={profile}",
        f"--database={Path(database).absolute()}",
        f"--environment={capture}",
        "--stopped-copy",
        *([f"--dotenv={Path('.env').absolute()}"] if Path(".env").is_file() else []),
    ]

    def run(*more: str) -> dict[str, Any]:
        return json.loads(core(settings, *arguments, *more, data=destination, result_on_failure=True))

    done = False
    try:
        if resume and revision is None:
            intent = json.loads((destination / "import-intent.json").read_text("utf-8"))
            revision = intent["source_revision"]
        elif revision is None:
            revision = run("--inspect")["revision"]
        result = run(f"--revision={revision}", *(["--resume"] if resume else []))
        done = result.get("ok") is True
        return {**result, "destination": str(destination)}
    finally:
        # An interrupted import resumes only with the same capture.
        if done or not destination.exists():
            capture.unlink(missing_ok=True)
