"""`yuki memory`: upstream's commands over the running Host's own `yuki-core operator` operations.

The Host is the only writer of its database, so nothing here opens that file.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from yuki.config import CommandUnavailable, Settings
from yuki.host_cli import HostRefused, control, operator

type Outcome = tuple[dict[str, Any], int]

# What each command would need from the Host before it could run here.
MISSING = {
    "audit": "Host 没有只读的记忆质量审计",
    "stats": "Host 没有按周的写入与召回统计",
    "hygiene scan": "Host 没有来源治理扫描",
    "hygiene apply": "Host 没有来源治理写入",
    "hygiene rebuild-fts": "Host 没有 FTS 重建操作",
    "hygiene task-scoped show": "Host 没有成批失效事实的计划",
    "hygiene task-scoped apply": "Host 没有成批失效事实的计划",
    "hygiene task-scoped revert": "Host 没有成批失效事实的计划",
    "resident select": "Host 没有按需的核心集模型挑选",
    "episodes status": "Host 没有经历目录的汇总状态",
    "episodes backfill-titles": "Host 没有按需的标题补写",
    "profile generate": "Host 没有离线的画像模型生成",
    "profile check": "Host 没有对全部画像的渲染校验",
    "profile status": "Host 没有画像维护的汇总状态",
}


def add_memory_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    memory = subparsers.add_parser("memory", help="Memory 来源审计与显式治理")
    commands = memory.add_subparsers(dest="memory_command", required=True)
    audit = commands.add_parser("audit", help="只读、无内容的生产数据库检查")
    audit.add_argument("--database-url", required=True)
    stats = commands.add_parser("stats", help="只读、无正文的写入与召回统计")
    stats.add_argument("--database-url", required=True)
    stats.add_argument("--hours", type=float, default=24)
    hygiene = commands.add_parser("hygiene", help="指纹保护的显式来源治理")
    hygiene_commands = hygiene.add_subparsers(dest="hygiene_command", required=True)
    scan = hygiene_commands.add_parser("scan")
    scan.add_argument("--database-url", required=True)
    apply = hygiene_commands.add_parser("apply")
    apply.add_argument("fingerprint")
    apply.add_argument("--database-url", required=True)
    rebuild_fts = hygiene_commands.add_parser("rebuild-fts", help="在独立维护窗口全量重建 FTS 索引")
    rebuild_fts.add_argument("fingerprint")
    rebuild_fts.add_argument("--database-url", required=True)
    _add_task_scoped_parser(hygiene_commands)
    _add_resident_parser(commands)
    _add_episodes_parser(commands)
    _add_profile_parser(commands)


def _add_task_scoped_parser(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    task_scoped = commands.add_parser(
        "task-scoped",
        help="按计划文件（只有 fact ID 与签名）成批失效事实：show 查看，apply 执行，可 revert",
    )
    task_commands = task_scoped.add_subparsers(dest="task_scoped_command", required=True)
    for name, text in (
        ("show", "列出计划里的 fact ID、主人与 kind"),
        ("apply", "全部事实仍 active 且签名一致才逐条失效（administrator_invalidated）"),
        ("revert", "恢复计划里仍以 administrator_invalidated 失效的事实"),
    ):
        parser = task_commands.add_parser(name, help=text)
        parser.add_argument("--plan", type=Path, required=True)
        parser.add_argument("--database-url", help="默认使用当前配置的数据库")
        if name == "show":
            parser.add_argument(
                "--content", action="store_true", help="同时打印正文；只在部署环境内使用"
            )


def _add_resident_parser(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    resident = commands.add_parser(
        "resident", help="常驻记忆核心集：查看、渲染、检查、改写与挑选；不看运行时开关"
    )
    resident_commands = resident.add_subparsers(dest="resident_command", required=True)

    def owner_arguments(
        parser: argparse.ArgumentParser, *, allow_self: bool
    ) -> argparse.ArgumentParser:
        group = parser.add_mutually_exclusive_group(required=True)
        group.add_argument("--space", help="群 space ID")
        if allow_self:
            group.add_argument("--self", dest="self_owner", action="store_true")
        parser.add_argument("--database-url", help="默认使用当前配置的数据库")
        return parser

    show = owner_arguments(
        resident_commands.add_parser("show", help="列出群或 SELF 的明确事实 ID 与核心集"),
        allow_self=True,
    )
    show.add_argument("--content", action="store_true", help="同时打印正文")
    render = resident_commands.add_parser("render", help="打印该会话此刻会渲染出的常驻段")
    render.add_argument("--conversation", required=True)
    render.add_argument("--database-url")
    check = resident_commands.add_parser(
        "check", help="对全部会话做两次只读渲染，输出渲染出的 fact ID 与不稳定的会话"
    )
    check.add_argument("--database-url")
    set_command = owner_arguments(
        resident_commands.add_parser("set", help="改写并锁定核心集（source=owner）"),
        allow_self=True,
    )
    set_command.add_argument("--facts", required=True, help="逗号分隔的有序 fact ID；空串清空")
    owner_arguments(
        resident_commands.add_parser("unlock", help="把核心集交还 Dream 挑选"), allow_self=False
    )
    select_command = owner_arguments(
        resident_commands.add_parser(
            "select", help="立即用 memory_dream 模型路由对一个主人跑一次挑选"
        ),
        allow_self=False,
    )
    select_command.add_argument("--dry-run", action="store_true", help="只打印结果，不写库")
    select_command.add_argument("--content", action="store_true", help="同时打印正文")
    status = resident_commands.add_parser("status", help="到期主人、最早未看候选与各主人修订号")
    status.add_argument("--database-url")


def _add_episodes_parser(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    episodes = commands.add_parser(
        "episodes",
        help="经历目录和标题的管理修改立即保存，Dream 收尾时发布到主对话",
    )
    episode_commands = episodes.add_subparsers(dest="episodes_command", required=True)
    render = episode_commands.add_parser("render", help="打印该会话已发布的经历目录")
    render.add_argument("--conversation", required=True)
    check = episode_commands.add_parser(
        "check", help="对全部会话做两次只读渲染，输出列出的 fact ID 与不稳定的会话"
    )
    show = episode_commands.add_parser(
        "show", help="该会话受众的长期印象（编号、日期、进入时间、来源）、锁定与修订号"
    )
    show.add_argument("--conversation", required=True)
    show.add_argument("--content", action="store_true", help="同时打印标题；只在部署环境内使用")
    set_command = episode_commands.add_parser(
        "set", help="改写长期印象并锁定（source=owner），至多 10 条、须本受众此刻可见"
    )
    set_command.add_argument("--conversation", required=True)
    set_command.add_argument("--facts", required=True, help="逗号分隔的 fact ID；空串清空")
    lock = episode_commands.add_parser("lock", help="锁定：不调模型，离开者直接归档")
    lock.add_argument("--conversation", required=True)
    unlock = episode_commands.add_parser("unlock", help="解锁：交还 Dream 比较")
    unlock.add_argument("--conversation", required=True)
    generate = episode_commands.add_parser(
        "generate", help="用 memory_dream 模型路由从全部历史折叠出首版，写计划文件；不写库"
    )
    which = generate.add_mutually_exclusive_group(required=True)
    which.add_argument("--conversation")
    which.add_argument("--all", action="store_true", help="全部有可见经历的受众")
    generate.add_argument("--out", type=Path, required=True)
    apply = episode_commands.add_parser(
        "apply", help="修订号仍一致的受众写入计划；改过长期印象的自动锁定"
    )
    apply.add_argument("plan", type=Path)
    backfill = episode_commands.add_parser(
        "backfill-titles",
        help="为无标题的 active 经历补标题（recompose 取 focus，其余走 memory_dream）",
    )
    backfill.add_argument("--dry-run", action="store_true", help="只打印 fact ID 与标题，不写库")
    backfill.add_argument("--limit", type=int, help="最多处理这么多条，按 fact ID 升序")
    set_title = episode_commands.add_parser("set-title", help="改写一条经历的标题")
    set_title.add_argument("--fact", type=int, required=True)
    set_title.add_argument("--text", required=True)
    status = episode_commands.add_parser(
        "status",
        help="水位、运行中的 Dream、标题覆盖与每个受众的落后、待比较、近 7 天换入与最早印象",
    )
    for parser in (
        render,
        check,
        show,
        set_command,
        lock,
        unlock,
        generate,
        apply,
        backfill,
        set_title,
        status,
    ):
        parser.add_argument("--database-url", help="默认使用当前配置的数据库")


def _add_profile_parser(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    profile = commands.add_parser(
        "profile",
        help="人物画像：查看、历史、对比、回滚、锁定、离线生成与写入、群活跃名单、检查与状态",
    )
    profile_commands = profile.add_subparsers(dest="profile_command", required=True)

    def target(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
        parser.add_argument("--person", required=True, help="Person ID，按根解析")
        parser.add_argument("--audience", choices=("public", "private"), required=True)
        return parser

    show = target(profile_commands.add_parser("show", help="当前版本、来源、锁定、签名与条目编号"))
    show.add_argument("--content", action="store_true", help="同时打印正文；只在部署环境内使用")
    history = target(profile_commands.add_parser("history", help="全部版本：来源、原因、条目数"))
    diff = target(profile_commands.add_parser("diff", help="两个版本按条目对比"))
    diff.add_argument("--from", dest="from_version", type=int, required=True)
    diff.add_argument("--to", dest="to_version", type=int, required=True)
    diff.add_argument("--content", action="store_true", help="同时打印正文；只在部署环境内使用")
    rollback_command = target(
        profile_commands.add_parser(
            "rollback", help="以版本 N 的条目生成新版本（source=owner），校验后自动锁定"
        )
    )
    rollback_command.add_argument("--to", dest="to_version", type=int, required=True)
    lock = target(profile_commands.add_parser("lock", help="Dream 挑选跳过该画像；程序清理照常"))
    unlock = target(profile_commands.add_parser("unlock", help="把画像交还 Dream 挑选"))
    generate = profile_commands.add_parser(
        "generate", help="用 memory_dream 模型路由生成画像，写进计划文件；不写库"
    )
    which = generate.add_mutually_exclusive_group(required=True)
    which.add_argument("--person", help="Person ID，按根解析")
    which.add_argument("--displayed", action="store_true", help="最近一次 Dream 窗口的维护集合")
    generate.add_argument(
        "--audience", choices=("public", "private"), help="只配合 --person；省略时两份都生成"
    )
    generate.add_argument("--out", type=Path, required=True)
    apply = profile_commands.add_parser(
        "apply", help="签名与当前版本号仍一致的画像写新版本；改过条目的自动锁定"
    )
    apply.add_argument("plan", type=Path)
    members = profile_commands.add_parser("members", help="查看或固定群活跃名单")
    members.add_argument("--space", required=True, help="群 space ID")
    pin = members.add_mutually_exclusive_group()
    pin.add_argument("--pin", help="逗号分隔的 Person ID，最多 5 个，按根解析")
    pin.add_argument("--unpin", action="store_true", help="交还 Dream，下次收尾重算")
    check = profile_commands.add_parser(
        "check",
        help="对全部画像做渲染时校验，并只读渲染全部会话核对画像出现位置；有违规时退出码 1",
    )
    status = profile_commands.add_parser(
        "status", help="最近一次名单窗口、维护集合、到期画像与各画像版本"
    )
    for parser in (
        show,
        history,
        diff,
        rollback_command,
        lock,
        unlock,
        generate,
        apply,
        members,
        check,
        status,
    ):
        parser.add_argument("--database-url", help="默认使用当前配置的数据库")


def _require_own_database(settings: Settings, url: str | None) -> None:
    """`--database-url` may only name the Host's own database: a second one would mean a second writer."""
    if url is None:
        return
    own = (settings.core_data / "core.sqlite").resolve()
    scheme, found, path = url.partition(":///")
    if found and scheme in {"sqlite", "sqlite+aiosqlite"} and path and Path(path).resolve() == own:
        return
    # The refused value is not repeated: a database URL can carry a password.
    raise ValueError(
        f"--database-url 只接受正在运行的 Host 自己的数据库 {own}：每个数据库只能有一个写入者"
    )


def memory_command(settings: Settings, args: argparse.Namespace) -> int:
    names = [args.memory_command]
    for level in ("hygiene", "task_scoped", "resident", "episodes", "profile"):
        if (value := getattr(args, f"{level}_command", None)) is not None:
            names.append(value)
    name = " ".join(names)
    if name == "stats" and not 0 < args.hours <= 24 * 90:
        raise ValueError("hours must be within (0, 2160]")
    if name in MISSING:
        raise CommandUnavailable(f"memory {name}", MISSING[name])
    _require_own_database(settings, args.database_url)
    run = {"resident": _resident, "episodes": _episodes, "profile": _profile}[args.memory_command]
    payload, code = run(settings, names[-1], args)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def _contents(settings: Settings, facts: Sequence[int], field: str) -> dict[str, Any]:
    """`text` or `title` of each fact that exists, by its number."""
    if not facts:
        return {}
    found = operator(settings, "memory", "content", ",".join(map(str, facts)))["facts"]
    return {number: fact[field] for number, fact in found.items()}


def _check(settings: Settings, layer: str) -> dict[str, Any]:
    """Render every conversation twice, reading only."""
    listed = operator(settings, "memory", "conversations")
    resident = layer == "resident"
    rendered: list[dict[str, Any]] = []
    unstable = []
    for row in listed["conversations"]:
        entry = f"--entry={row['id']}"
        first, second = (operator(settings, "memory", layer, "render", entry) for _ in range(2))
        if first != second:
            unstable.append(row["id"])
        facts = first["fact_ids"] if resident else [*first["memorable"], *first["window"]]
        if facts:
            shown = {
                "conversation_id": row["id"],
                "kind": row["kind"],
                "person_id": row["person"],
                "space_id": row["space"],
            }
            if resident:
                shown |= {"fact_ids": facts, "omitted_explicit": first["omitted_explicit"]}
            else:
                shown["index_fact_ids"] = facts
            rendered.append(shown)
    return {
        "conversations": len(listed["conversations"]),
        **({} if resident else {"through_fact_id": listed["through"]}),
        "with_resident_segment" if resident else "with_episodes": len(rendered),
        "unstable": unstable,
        "rendered": rendered,
    }


# ---------------------------------------------------------------- resident


def _label(owner: str) -> str:
    return "self:self" if owner == "self" else owner


def _core_set(current: dict[str, Any] | None) -> dict[str, Any] | None:
    if current is None:
        return None
    return {
        "fact_ids": current["fact_ids"],
        "source": current["source"],
        "revision": current["revision"],
        "considered_through_fact_id": current["considered_through"],
        "selected_at": current["selected_at"],
    }


def _resident(settings: Settings, action: str, args: argparse.Namespace) -> Outcome:
    if action == "render":
        shown = operator(settings, "memory", "resident", "render", f"--entry={args.conversation}")
        print(shown["text"])
        return {key: shown[key] for key in ("fact_ids", "omitted_explicit")}, 0
    if action == "check":
        return _check(settings, "resident"), 0
    if action == "status":
        found = operator(settings, "memory", "resident", "status")
        sets = [{"owner": _label(i["owner"]), **(_core_set(i["core_set"]) or {})} for i in found["sets"]]
        selected = [i["selected_at"] for i in sets if i.get("source") == "dream" and i["selected_at"]]
        return {
            "due_owners": len(found["due_owners"]),
            "oldest_pending_at": found["oldest_pending_at"],
            "queue": [_label(owner) for owner in found["due_owners"]],
            "last_selected_at": max(selected, default=None),
            "sets": sets,
        }, 0
    own = getattr(args, "self_owner", False)
    owner = "--self" if own else f"--space={args.space}"
    if action == "show":
        found = operator(settings, "memory", "resident", "show", owner)
        current = _core_set(found["core_set"])
        payload = {
            "owner": _label(found["owner"]),
            "explicit_fact_ids": found["explicit"],
            "core_set": current,
        }
        if args.content:
            facts = [*found["explicit"], *(current["fact_ids"] if current else ())]
            payload["content"] = _contents(settings, facts, "text")
        return payload, 0
    if action == "unlock":
        found = operator(settings, "memory", "resident", "unlock", owner)
        return {"owner": _label(found["owner"]), "unlocked": found["unlocked"]}, 0
    chosen = ",".join(str(number) for number in _numbers(args.facts))
    try:
        found = operator(settings, "memory", "resident", "set", owner, f"--facts={chosen}")
    except HostRefused as error:
        return {"owner": "self:self" if own else f"space:{args.space}", "error": str(error)}, 1
    return {"owner": _label(found["owner"]), "core_set": _core_set(found["core_set"])}, 0


def _numbers(text: str) -> list[int]:
    return [int(item) for item in text.split(",") if item.strip()]


# ---------------------------------------------------------------- episodes


def _episodes(settings: Settings, action: str, args: argparse.Namespace) -> Outcome:
    if action == "generate":
        return _episodes_generate(settings, args)
    if action == "apply":
        return _episodes_apply(settings, args.plan)
    if action == "check":
        return _check(settings, "episodes"), 0
    if action == "set-title":
        try:
            found = operator(settings, "memory", "episodes", "set-title", "--", str(args.fact), args.text)
        except HostRefused as error:
            return {"fact_id": args.fact, "error": str(error)}, 1
        return {"fact_id": found["fact_id"], "title": found["title"]}, 0
    entry = f"--entry={args.conversation}"
    if action == "render":
        shown = operator(settings, "memory", "episodes", "render", entry)
        print(shown["index_text"])
        return {
            "memorable_fact_ids": shown["memorable"],
            "window_fact_ids": shown["window"],
            "index_fact_ids": [*shown["memorable"], *shown["window"]],
            "through_fact_id": shown["through"],
        }, 0
    if action == "show":
        found = operator(settings, "memory", "episodes", "show", entry)
        exists = "row" not in found
        memorable = found["memorable"] if exists else []
        if args.content:
            titles = _contents(settings, [row["fact_id"] for row in memorable], "title")
            memorable = [
                {**row, "title": titles[number]} if (number := str(row["fact_id"])) in titles else row
                for row in memorable
            ]
        return {
            "owner": found["owner"],
            "exists": exists,
            "locked": found["locked"] if exists else False,
            "revision": found["revision"] if exists else 0,
            "through_fact_id": found["through"] if exists else None,
            "recent": found["window"] if exists else 0,
            "pending": found["pending"] if exists else 0,
            "memorable": memorable,
        }, 0
    if action == "set":
        facts = _numbers(args.facts)
        try:
            found = operator(
                settings, "memory", "episodes", "set", entry, "--facts=" + ",".join(map(str, facts))
            )
        except HostRefused as error:
            return {"error": error.code, "fact_ids": _cited(error)}, 1
        return {"owner": found["owner"], "memorable": facts, "revision": found["revision"]}, 0
    try:
        return operator(settings, "memory", "episodes", action, entry), 0
    except HostRefused as error:
        if error.code != "no_index_row":
            raise
        # Asked for, not read out of the refusal: its text may repeat what was typed.
        found = operator(settings, "memory", "episodes", "show", entry)
        return {"error": error.code, "owner": found["owner"]}, 1


def _cited(error: HostRefused) -> list[int]:
    """The fact IDs of a refusal such as `unavailable_fact: [1, 2]`."""
    try:
        found = json.loads(str(error).partition(": ")[2])
    except ValueError:
        return []
    return found if isinstance(found, list) else []


def _episodes_generate(settings: Settings, args: argparse.Namespace) -> Outcome:
    which = "--all" if args.all else f"--entry={args.conversation}"
    plans = operator(settings, "memory", "episodes", "generate", which)["plans"]
    plan = {
        "generated_at": datetime.now(UTC).isoformat(),
        "indexes": [_plan_index(item) for item in plans],
    }
    args.out.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", "utf-8")
    # The Host folds the plan from what it already holds and calls no model.
    return {"output": str(args.out), "planned": len(plans), "model_calls": 0, "rejected": []}, 0


def _plan_index(plan: dict[str, Any]) -> dict[str, Any]:
    """One audience as upstream's plan file has it. The Host gives no reasons."""
    kind, _, owner = plan["owner"].partition(":")
    return {
        "owner_kind": kind,
        "owner_id": owner,
        "base_revision": plan["base_revision"],
        "through_fact_id": plan["through"],
        "recent_fact_ids": plan["recent"],
        "generated": plan["generated"],
        "memorable": plan["memorable"],
        "reasons": [],
    }


def _index_plan(index: dict[str, Any]) -> dict[str, Any]:
    kind = "private" if index["owner_kind"] == "private" else "space"
    return {
        "owner": f"{kind}:{index['owner_id']}",
        "base_revision": index["base_revision"],
        "through": index["through_fact_id"],
        "recent": index["recent_fact_ids"],
        "generated": index["generated"],
        "memorable": index["memorable"],
    }


# One apply is one transaction of the Host's writer, so a long plan goes in several short ones.
PLAN_BATCH = 128 * 1024 - 1


def _episodes_apply(settings: Settings, path: Path) -> Outcome:
    try:
        plans = [_index_plan(index) for index in json.loads(path.read_text("utf-8"))["indexes"]]
    except (KeyError, TypeError, ValueError):
        raise ValueError("这不是 `yuki memory episodes generate` 写出的计划文件") from None
    batches: list[str] = []
    batch: list[Any] = []
    for plan in plans:
        if batch and len(json.dumps({"plans": [*batch, plan]}).encode()) > PLAN_BATCH:
            batches.append(json.dumps({"plans": batch}))
            batch = []
        batch.append(plan)
    if batch:
        batches.append(json.dumps({"plans": batch}))
    result: dict[str, Any] = {"applied": [], "rejected": []}
    for text in batches:
        done = operator(settings, "memory", "episodes", "apply", "--", text)
        for key, rows in result.items():
            rows.extend(done[key])
    return result, int(bool(result["rejected"]))


# ---------------------------------------------------------------- profile


def _profile(settings: Settings, action: str, args: argparse.Namespace) -> Outcome:
    def read(method: str, **body: Any) -> Any:
        return control(settings, "read", f"memory.profile.{method}", body)

    def write(method: str, **body: Any) -> Any:
        return control(
            settings, "write", f"memory.profile.{method}", {"request_id": str(uuid4()), **body}
        )

    try:
        if action == "apply":
            return _profile_apply(read, write, args.plan)
        if action == "members":
            return _profile_members(read, write, args), 0
        person = str(args.person)
        head = read("show", person_id=person, audience=args.audience, content=False)
        if head["merged_into"]:
            person = head["merged_into"]
            head = read("show", person_id=person, audience=args.audience, content=False)
        target = {"person_id": person, "audience": args.audience}
        if action == "show":
            return _profile_show(read, target, content=args.content), 0
        if action == "history":
            return _profile_history(read, target), 0
        if action == "diff":
            found = read("diff", **target, **{"from": args.from_version, "to": args.to_version})
            return _profile_diff(found, args.audience, content=args.content), 0
        if action == "rollback":
            done = write(
                "rollback", **target, expected_version=head["version"], version=args.to_version
            )
            return {
                "person_id": done["person_id"],
                "audience": args.audience,
                "rolled_back_to": args.to_version,
                "written": done["written"],
                "current_version": done["version"],
                "locked": done["locked"],
                # The Host names the facts that failed, not the entries they took with them.
                "dropped": None,
                "dropped_fact_ids": done["dropped"],
                "replaced": None,
            }, 0
        done = write(action, **target)
        return {
            "person_id": done["person_id"],
            "audience": args.audience,
            "current_version": done["version"],
            "locked": done["locked"],
        }, 0
    except HostRefused as error:
        return {"error": _profile_code(error)}, 1


def _profile_code(error: HostRefused) -> str:
    return "version_changed" if error.code == "version_conflict" else error.code


def _entry(entry: dict[str, Any], *, content: bool) -> dict[str, Any]:
    shown = {"section": entry["section"], "fact_ids": entry["fact_ids"]}
    return {**shown, "text": entry["text"]} if content else shown


def _profile_show(read: Callable[..., Any], target: dict[str, str], *, content: bool) -> dict[str, Any]:
    found = read("show", **target, content=True)
    versions = read("history", **target, content=True)["versions"]
    current = next((v for v in versions if v["version"] == found["version"]), {})
    available = found["available"] or {}
    return {
        **target,
        "current_version": found["version"],
        "source": current.get("source"),
        "reason": current.get("reason"),
        "locked": found["locked"],
        "considered_signature": found["signature"],
        "available_signature": available.get("signature"),
        # The Host counts the available facts and does not list them.
        "available_fact_ids": None,
        "available_facts": available.get("facts"),
        "attempted_at": found["attempted_at"],
        "entries": [_entry(entry, content=content) for entry in found["entries"]],
        "topics": [{key: t[key] for key in ("text", "fact_ids")} for t in found["topics"] or []],
    }


def _profile_history(read: Callable[..., Any], target: dict[str, str]) -> dict[str, Any]:
    versions = read("history", **target, content=True)["versions"]
    return {
        **target,
        "versions": [
            {
                **{key: v[key] for key in ("version", "source", "reason", "created_at", "entries")},
                "dream_run_public_id": v["run"],
            }
            for v in versions
        ],
    }


def _profile_diff(found: dict[str, Any], audience: str, *, content: bool) -> dict[str, Any]:
    return {
        "audience": audience,
        "from": found["from"],
        "to": found["to"],
        "added": [_entry(entry, content=content) for entry in found["added"]],
        "removed": [_entry(entry, content=content) for entry in found["removed"]],
        "rewritten": [
            {"from": _entry(before, content=content), "to": _entry(after, content=content)}
            for before, after in found["rewritten"]
        ],
        "unchanged": found["unchanged"],
        "reordered": found["reordered"],
    }


def _profile_members(
    read: Callable[..., Any], write: Callable[..., Any], args: argparse.Namespace
) -> dict[str, Any]:
    if args.pin is not None:
        write("pin", space=args.space, persons=[i.strip() for i in args.pin.split(",") if i.strip()])
    elif args.unpin:
        write("unpin", space=args.space)
    found = read("members", space=args.space)
    members = found["source"] and {
        "person_ids": found["members"],
        "source": found["source"],
        "dream_run_public_id": found["run"],
        "updated_at": found["updated_at"],
    }
    return {"space_id": args.space, "members": members}


def _profile_apply(read: Callable[..., Any], write: Callable[..., Any], path: Path) -> Outcome:
    applied, rejected = [], []
    for item in json.loads(path.read_text("utf-8"))["profiles"]:
        target = {"person_id": item["person_id"], "audience": item["audience"]}
        try:
            applied.append(_apply_profile(read, write, target, item))
        except HostRefused as error:
            outcome = {**target, "code": _profile_code(error)}
            if facts := _cited(error):
                outcome["fact_ids"] = facts
            rejected.append(outcome)
    return {"applied": applied, "rejected": rejected}, int(bool(rejected))


def _apply_profile(
    read: Callable[..., Any], write: Callable[..., Any], target: dict[str, str], item: dict[str, Any]
) -> dict[str, Any]:
    head = read("show", **target, content=False)
    if head["version"] != item["base_version"]:
        raise HostRefused("version_changed")
    if (head["available"] or {}).get("signature") != item["signature"]:
        raise HostRefused("signature_changed")
    entries, topics = _folded(item["entries"]), _folded(item["topics"], topics=True)
    edited = (entries, topics) != (
        _folded(item["generated"]),
        _folded(item["generated_topics"], topics=True),
    )
    done = write(
        "apply",
        **target,
        expected_version=item["base_version"],
        signature=item["signature"],
        entries=entries,
        topics=topics,
        reason=f"owner apply{' (edited)' if edited else ''}: {item.get('reason') or ''}",
        # One transaction writes the version, its signature and the lock.
        keep_lock=not edited,
        incomplete=not item.get("complete", True),
    )
    return {
        "person_id": done["person_id"],
        "audience": target["audience"],
        "version": done["version"],
        "written": done["written"],
        "edited": edited,
        "locked": done["locked"],
    }


def _folded(entries: list[dict[str, Any]], *, topics: bool = False) -> list[dict[str, Any]]:
    """Entries as the Host keeps them: reformatting a line is not an edit."""
    folded = []
    for entry in entries:
        row = {"text": " ".join(entry["text"].split()), "fact_ids": entry["fact_ids"]}
        if not topics:
            row["section"] = " ".join((entry.get("section") or "").split()) or None
        folded.append(row)
    return folded
