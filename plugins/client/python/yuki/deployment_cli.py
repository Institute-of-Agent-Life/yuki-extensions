"""Deployment commands: the data directory, the gateway contract, the setup program and legacy models."""

from __future__ import annotations

import argparse
import hashlib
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
    """Import a stopped legacy installation's model settings, for the next start of the Host to use."""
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
# The Host's own model file and its keys. deploy/start.sh gives the Host this one whenever it is there, and an
# upgrade leaves it as it is. The original file stays for the previous image.
_IN_USE = Path("webui-config/yuki-core")
_MODELS, _KEYS = "model_profiles.toml", "model_profiles.secrets.json"
# yuki-core's record of a conversion that was interrupted. The next start finishes it.
_CONVERSION = ".python-upgrade-models.json"
# What an import was made from, in its directory, and whether its files were given to the Host.
_SOURCE = "source.json"


class _ForeignFile(Exception):
    """Something this command did not make is in its place."""


def _create(path: Path) -> int:
    return os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)


@contextmanager
def _only_import(folder: Path) -> Iterator[int | None]:
    """Hold the model file's directory, or yield None. An import does not run without this lock."""
    try:
        import fcntl
    except ImportError:
        yield None
        return
    held = os.open(folder, os.O_RDONLY)
    try:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield None
            return
        yield held
    finally:
        os.close(held)


@contextmanager
def _stopped(database: Path) -> Iterator[int | None]:
    """Hold the lock a Bot of upstream holds while it runs, or yield None. `database` is its resolved path."""
    import fcntl

    with open(f"{database}.application.lock", "a+b") as held:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
            return
        yield held.fileno()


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


def _copy_stopped(database: Path, copy: Path) -> None:
    """Copy a stopped installation's database, WAL included."""
    os.close(_create(copy))
    with (
        closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as source,
        closing(sqlite3.connect(copy)) as target,
    ):
        source.backup(target)
        target.execute("PRAGMA journal_mode=DELETE")


def _digest(path: Path) -> str | None:
    """The SHA-256 of a file, or None when it is not there."""
    try:
        with open(path, "rb") as file:
            return hashlib.file_digest(file, "sha256").hexdigest()
    except FileNotFoundError:
        return None


def _source(profile: Path, database: Path) -> dict[str, Any]:
    """What an import is made from. The environment is not in it: whoever imports is told which of its settings
    to take out, and a repeat after that is still a repeat."""
    log = Path(f"{database}-wal")
    return {
        "profile": str(profile),
        "database": str(database),
        "files": {"profile": _digest(profile), "sidecar": _digest(profile.with_name(_KEYS))},
        # An empty log says nothing, and reading a database can leave one.
        "rows": [_digest(database), _digest(log) if log.exists() and log.stat().st_size else None],
    }


def _write(path: Path, content: bytes) -> None:
    """A whole private file, or none, in the place of the one that is there."""
    staged = path.with_name(f".{path.name}.{uuid4()}")
    try:
        with os.fdopen(_create(staged), "wb") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def _finished(folder: Path) -> dict[str, Any] | None:
    """The report of a complete import whose files are the ones it wrote, or None."""
    try:
        result = json.loads((folder / "reconciliation.json").read_text("utf-8"))
        tomllib.loads((folder / _MODELS).read_text("utf-8"))
        written = {name: digest for name in (_MODELS, _KEYS) if (digest := _digest(folder / name)) is not None}
    except (OSError, ValueError):
        return None
    if (
        not isinstance(result, dict)
        or result.get("ok") is not True
        or result.get("status") != "reconciled"
        or not isinstance(result.get("source_revision"), int)
        or not isinstance(result.get("revision"), int)
        or not isinstance(result.get("source_files"), dict)
        or result.get("files") != written
    ):
        return None
    return result


def _made_from(result: dict[str, Any], source: dict[str, Any]) -> bool:
    """Whether yuki-core read the files `source` describes."""
    return all(result["source_files"].get(name) == digest for name, digest in source["files"].items())


def _taken(folder: Path) -> bool:
    """Whether the Host has a model file or keys of its own, or an upgrade is making them."""
    return any(os.path.lexists(folder / name) for name in (_MODELS, _KEYS, _CONVERSION))


def _put_in_use(bundle: Path, source: dict[str, Any]) -> bool:
    """Give the Host the imported files. False when it has others, which stay as they are."""
    in_use = _IN_USE.absolute()
    # The file the Host opens comes last. A run stopped between the two finds its own keys there.
    contents = {name: (bundle / name).read_bytes() for name in (_KEYS, _MODELS) if (bundle / name).exists()}
    if os.path.lexists(in_use / _CONVERSION) or (_KEYS not in contents and os.path.lexists(in_use / _KEYS)):
        return False
    for name, content in contents.items():
        path = in_use / name
        if os.path.lexists(path) and (path.is_symlink() or path.read_bytes() != content):
            return False
    in_use.mkdir(0o700, parents=True, exist_ok=True)
    for name, content in contents.items():
        if not (in_use / name).exists():
            _write(in_use / name, content)
    # From here on the Host may change them, and a repeat leaves them alone.
    _write(bundle / _SOURCE, json.dumps({**source, "in_use": True}).encode())
    return True


def _repeated(destination: Path, source: dict[str, Any], revision: int | None) -> dict[str, Any] | None:
    """The answer to an import that was made before, or None when `destination` is no complete import."""
    try:
        made = json.loads((destination / _SOURCE).read_text("utf-8"))
    except (OSError, ValueError):
        return None
    result = _finished(destination)
    if result is None or not isinstance(made, dict):
        return None
    where = {"destination": str(destination)}
    given = made.pop("in_use", None) is True
    if made != source or not _made_from(result, source):
        return {"ok": False, "error_category": "import_source_changed", **where}
    # The old revision names the source, and the new one what was made of it, as a second run upstream is given.
    if revision not in (None, result["source_revision"], result["revision"]):
        return {"ok": False, "error_category": "source_revision_changed", **where}
    in_use = _IN_USE.absolute()
    if not (given and (in_use / _MODELS).is_file()) and not _put_in_use(destination, source):
        return {"ok": False, "error_category": "host_models_exist", "path": str(in_use), **where}
    return {
        "ok": True,
        "status": "reconciled",
        **{name: result[name] for name in ("source_revision", "revision", "files")},
        "migrated": [],
        "consumed_env_fields": [],
        "apply_mode": "restart",
        **where,
        "in_use": str(in_use / _MODELS),
        "replayed": True,
    }


def _import_models(settings: Settings, revision: int | None) -> dict[str, Any]:
    profile = Path(settings.get("MODEL_PROFILES_FILE", "webui-config/model_profiles.toml")).absolute()
    url = settings.get("DATABASE_URL", "sqlite+aiosqlite:///./data/yuki.db")
    scheme, _, name = url.partition(":///")
    if scheme not in {"sqlite", "sqlite+aiosqlite"} or not name:
        return {"ok": False, "error_category": "unsupported_legacy_database"}
    # A running Bot has its lock beside the file itself, not beside a link to it.
    database = Path(name).expanduser().resolve(strict=False)
    destination, work = profile.with_name("yuki-core-models"), profile.with_name(_WORK)
    with _only_import(profile.parent) as alone:
        if alone is None:
            return {"ok": False, "error_category": "import_active"}
        try:
            # What an interrupted run left holds keys. The originals are as they were, so it starts again.
            _discard(work)
        except _ForeignFile:
            return {"ok": False, "error_category": "foreign_import_file", "path": str(work)}
        if not database.is_file():
            return {"ok": False, "error_category": "legacy_database_missing"}
        # Both locks are held until the Host has the files, by yuki-core too while it reads.
        with _stopped(database) as stopped:
            if stopped is None:
                return {"ok": False, "error_category": "application_active"}
            source = _source(profile, database)
            if os.path.lexists(destination):
                return _repeated(destination, source, revision) or {
                    "ok": False,
                    "error_category": "destination_exists",
                    "destination": str(destination),
                }
            if _taken(_IN_USE.absolute()):
                return {"ok": False, "error_category": "host_models_exist", "path": str(_IN_USE.absolute())}
            try:
                _begin(work)
                return _import_copy(settings, revision, source, work, destination, (alone, stopped))
            except sqlite3.Error:
                return {"ok": False, "error_category": "legacy_database_unreadable"}
            finally:
                _discard(work)


def _import_copy(
    settings: Settings,
    revision: int | None,
    source: dict[str, Any],
    work: Path,
    destination: Path,
    locks: tuple[int, int],
) -> dict[str, Any]:
    # yuki-core takes the old process environment as a file, and retires the rows it imported. The
    # environment holds keys, and the rows belong to the installation: it is given private copies of both.
    capture, copy, bundle = work / "environment.json", work / "source.sqlite", work / "models"
    profile = Path(source["profile"])
    _copy_stopped(Path(source["database"]), copy)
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
        return json.loads(core(settings, *arguments, *more, data=bundle, result_on_failure=True, locks=locks))

    if revision is None:
        inspected = run("--inspect")
        if "revision" not in inspected:
            return inspected
        revision = inspected["revision"]
    result = run(f"--revision={revision}")
    if result.get("ok") is not True:
        return {**result, "destination": str(destination)}
    written = _finished(bundle)
    if written is None or written["revision"] != result.get("revision"):
        return {"ok": False, "error_category": "destination_unconfirmed"}
    if not _made_from(written, source):
        return {"ok": False, "error_category": "import_source_changed"}
    _write(bundle / _SOURCE, json.dumps(source).encode())
    # Complete, or not there at all. A run stopped after this is finished by the next.
    bundle.rename(destination)
    if not _put_in_use(destination, source):
        return {
            "ok": False,
            "error_category": "host_models_exist",
            "path": str(_IN_USE.absolute()),
            "destination": str(destination),
        }
    return {**result, "destination": str(destination), "in_use": str(_IN_USE.absolute() / _MODELS)}
