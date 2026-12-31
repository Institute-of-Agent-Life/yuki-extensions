"""Deployment commands: the data directory, the gateway contract, the setup program and legacy models."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import stat
import tomllib
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

from yuki.config import Settings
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
            core(settings, "init", "--memory-mode", "lexical-only")
        # Only a character that has no name of its own yet takes this one.
        named = () if name is None else (f"--character-name={name}",)
        character = json.loads(core(settings, "migrate", *named)).get("character") or {}
    # A running Host migrated its database when it started, and its character has a name since then.
    # Upstream prints the character it was asked to name, and nothing else.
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


# The settings yuki-core's legacy importer reads. Nothing else of this process is written down.
_IMPORTED_SETTINGS = ("LLM_", "MEMORY_EMBEDDING_", "VISION_", "ASR_", "WEB_")


def _model_environment(profile: Path) -> dict[str, str]:
    """The model settings of this process, with the variables the model file itself names."""
    named: set[str] = set()

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            named.update(v for k, v in value.items() if k.endswith("_env") and isinstance(v, str))
            for item in value.values():
                walk(item)

    try:
        walk(tomllib.loads(profile.read_text("utf-8")))
    except (OSError, ValueError):
        pass  # The importer reports the file itself.
    named.discard("YUKI_CONTROL_CREDENTIAL")
    return {k: v for k, v in os.environ.items() if k in named or k.upper().startswith(_IMPORTED_SETTINGS)}


# The directory of one import, beside the model file: the captured environment, the copy of the database, and
# the result until it is complete. The marker is written before anything else and removed last.
_WORK = ".yuki-core-models.import"
_MARKER = "operation.json"
_KIND = "yuki admin model migrate-legacy"


class _ForeignFile(Exception):
    """Something this command did not make is in its place."""


def _create(path: Path) -> int:
    return os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)


@contextmanager
def _only_import(folder: Path) -> Iterator[bool]:
    """Hold the model file's directory, or yield False. An import does not run without this lock."""
    try:
        import fcntl
    except ImportError:
        yield False
        return
    held = os.open(folder, os.O_RDONLY)
    try:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True
    finally:
        os.close(held)


def _own(work: Path) -> bool:
    """Whether `work` is a private directory of this command: marked, or left before it was marked."""
    try:
        found = work.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(found.st_mode) or found.st_mode & 0o077 or found.st_uid != os.geteuid():
        raise _ForeignFile
    try:
        marker = json.loads((work / _MARKER).read_text("utf-8"))
    except (OSError, ValueError):
        marker = None
    if isinstance(marker, dict) and marker.get("kind") == _KIND and marker.get("operation"):
        return True
    if any(work.iterdir()):
        raise _ForeignFile
    return False


def _discard(work: Path) -> None:
    """Remove this command's directory. Interrupted at any point, it is still recognized as its own."""
    for unused in work.parent.glob(f"{work.name}-*"):
        # A run stopped before the directory had its name. It holds the marker at most.
        with suppress(_ForeignFile):
            if _own(unused):
                (unused / _MARKER).unlink()
                unused.rmdir()
    if _own(work):
        for path in work.iterdir():
            if path.name == _MARKER:
                continue
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        (work / _MARKER).unlink()
    if work.exists():
        work.rmdir()


def _begin(work: Path) -> None:
    # Marked under another name first: a directory with this name has its marker, or nothing else in it.
    operation = str(uuid4())
    marked = work.with_name(f"{work.name}-{operation}")
    marked.mkdir(0o700)
    try:
        with os.fdopen(_create(marked / _MARKER), "w", encoding="utf-8") as file:
            json.dump({"kind": _KIND, "operation": operation}, file)
            file.flush()
            os.fsync(file.fileno())
        marked.rename(work)
    except BaseException:
        (marked / _MARKER).unlink(missing_ok=True)
        marked.rmdir()
        raise


def _copy_stopped(database: Path, copy: Path) -> bool:
    """Copy a stopped installation's database, WAL included. False when its Bot still runs."""
    with open(f"{database}.application.lock", "a+b") as held:
        if os.name != "nt":
            import fcntl

            try:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
        os.close(_create(copy))
        with (
            closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as source,
            closing(sqlite3.connect(copy)) as target,
        ):
            source.backup(target)
            target.execute("PRAGMA journal_mode=DELETE")
    return True


def _finished(destination: Path) -> dict[str, Any] | None:
    """The report of a complete import, or None."""
    try:
        result = json.loads((destination / "reconciliation.json").read_text("utf-8"))
        tomllib.loads((destination / "model_profiles.toml").read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return result if isinstance(result, dict) and result.get("ok") is True else None


def _import_models(settings: Settings, revision: int | None) -> dict[str, Any]:
    profile = Path(settings.get("MODEL_PROFILES_FILE", "webui-config/model_profiles.toml")).absolute()
    url = settings.get("DATABASE_URL", "sqlite+aiosqlite:///./data/yuki.db")
    scheme, _, name = url.partition(":///")
    if scheme not in {"sqlite", "sqlite+aiosqlite"} or not name:
        return {"ok": False, "error_category": "unsupported_legacy_database"}
    destination, work = profile.with_name("yuki-core-models"), profile.with_name(_WORK)
    with _only_import(profile.parent) as alone:
        if not alone:
            return {"ok": False, "error_category": "import_active"}
        try:
            # What an interrupted run left holds keys. The originals are as they were, so it starts again.
            _discard(work)
            if (result := _finished(destination)) is not None:
                return {**result, "destination": str(destination), "replayed": True}
            if os.path.lexists(destination):
                return {"ok": False, "error_category": "destination_exists", "destination": str(destination)}
            _begin(work)
        except _ForeignFile:
            return {"ok": False, "error_category": "foreign_import_file", "path": str(work)}
        try:
            return _import_copy(settings, revision, profile, Path(name).absolute(), work, destination)
        except sqlite3.Error:
            return {"ok": False, "error_category": "legacy_database_unreadable"}
        finally:
            _discard(work)


def _import_copy(
    settings: Settings, revision: int | None, profile: Path, original: Path, work: Path, destination: Path
) -> dict[str, Any]:
    # yuki-core takes the old process environment as a file, and retires the rows it imported. The
    # environment holds keys, and the rows belong to the installation: it is given private copies of both.
    capture, copy, bundle = work / "environment.json", work / "source.sqlite", work / "models"
    if not original.is_file():
        return {"ok": False, "error_category": "legacy_database_missing"}
    if not _copy_stopped(original, copy):
        return {"ok": False, "error_category": "application_active"}
    with os.fdopen(_create(capture), "w", encoding="utf-8") as file:
        json.dump(_model_environment(profile), file)
    arguments = [
        "import-models",
        f"--profile={profile}",
        f"--database={copy}",
        f"--environment={capture}",
        "--stopped-copy",
        *([f"--dotenv={Path('.env').absolute()}"] if Path(".env").is_file() else []),
    ]

    def run(*more: str) -> dict[str, Any]:
        return json.loads(core(settings, *arguments, *more, data=bundle, result_on_failure=True))

    if revision is None:
        inspected = run("--inspect")
        if "revision" not in inspected:
            return inspected
        revision = inspected["revision"]
    result = run(f"--revision={revision}")
    if result.get("ok") is True:
        if _finished(bundle) is None:
            return {"ok": False, "error_category": "destination_unconfirmed"}
        # Complete, or not there at all.
        bundle.rename(destination)
    return {**result, "destination": str(destination)}
