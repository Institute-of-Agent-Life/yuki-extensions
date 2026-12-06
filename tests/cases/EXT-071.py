"""EXT-071 Phase 0: plan the cleanup of this repository's regenerable output as a dry run that keeps
every package no Release vouches for and every file nothing recognizes, and count the completed cards
by unique ID.

The K00 fixtures run first on every platform: yuki-core's tools run from the locked bytes; the four
kinds of worktree; Releases whose records cannot vouch for a package; an approved cleanup replayed over
new data; a card accepted twice; and this host's part inside the build slot, while another card holds
it, without the checkout, and on a host that registers none. Then the real sources: the unique-card
reconciliation, the Release retention map, this host's dry-run plan and K16 steady judgement taken
inside the host's build slot, and the committed plan. Nothing outside the fixtures is deleted."""

import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

CARD = "EXT-071"
CORE_COMMIT = "1bccedd77c5d3f4eebe2da4fd97e537a03011bf9"
# What the card's K00 asks for, each answered by the checks tagged with it.
K00 = {
    "worktree-kinds": "merged, unmerged, dirty and receipt-only worktrees are each handled on their own",
    "release-hash": "a candidate whose Release states no original hash is never planned for deletion",
    "replay": "an approved cleanup replayed over new data deletes none of it",
    "ext028-once": "a card accepted twice counts once",
}


class Checks:
    """Every check in order; the first that fails stops the run with its name."""

    def __init__(self):
        self.rows = []

    def check(self, name, ok, k00=None, detail=None):
        self.rows.append({"name": name, "passed": bool(ok), **({"k00": k00} if k00 else {})})
        if not ok:
            raise AssertionError(name + ("" if detail is None else f": {detail!r}"))

    def equal(self, name, actual, expected, k00=None):
        self.check(name, actual == expected, k00, f"{actual!r} != {expected!r}")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                    "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
                   cwd=cwd, check=True, capture_output=True)


def quiet(paths):
    """An open-file probe that finds every path idle, for fixtures nobody else opens."""
    return {"held": {}, "complete": True, "method": "stub", "scope": "fixture"}


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def read(path):
    return path.read_bytes() if path.is_file() else None


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


def attempt(call):
    """(what call returns, None), or (None, the exception it raised), so a crash fails a named check."""
    try:
        return call(), None
    except Exception as error:  # every exception is the failure the check names
        return None, error


def slot_event(lock):
    """(owner, event) of the last entry in the build slot's log under lock, or None before any."""
    log = Path(lock) / "lease-log.jsonl"
    if not log.is_file():
        return None
    last = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    return last["owner"], last["event"]


# ---------------------------------------------------------------- K00 fixtures

FIXTURE_TOOLS = {
    "ci/v4/inventory.py": b'WHO = "locked inventory"\n',
    # Like the real budget.py, it imports inventory and reads its own source while it loads.
    "ci/v4/budget.py": b'import inspect\nimport inventory\n\n\ndef walk():\n    return "walked"\n\n\n'
                       b'WHO = "locked budget"\nSEES = inventory.WHO\nSOURCE = inspect.getsource(walk)\n',
    "ci/v4/clean.py": b'import budget\nimport inventory\nWHO = "locked clean"\nSEES = (budget.WHO, inventory.WHO)\n',
    "ci/v4/budget-policy.json": b'{"fixture": "policy"}\n',
    "ci/v4/roots.json": b'{"fixture": "roots"}\n',
}
SHADOW = b'WHO = SEES = SOURCE = "a module the import path offers"\n'


def contract_fixture(checks, core_tools, base):
    """The wrapper reads yuki-core at the locked commit, never its working tree, from a linked worktree
    too, refuses bytes that differ from the lock, a carried copy's included, and runs the modules from
    the bytes it verified, whatever a directory on the import path holds under their names."""
    workspace = base / "workspace"
    core = workspace / "yuki-core"
    for path, data in FIXTURE_TOOLS.items():
        write(core / path, data)
    git(core.parent, "init", "-q", "-b", "main", str(core))
    git(core, "add", ".")
    git(core, "commit", "-q", "-m", "tools")
    commit = subprocess.run(["git", "-C", str(core), "rev-parse", "HEAD"], capture_output=True, text=True,
                            check=True).stdout.strip()
    write(core / "ci/v4/budget.py", b'WHO = "an edit in yuki-core\'s working tree"\n')
    ext = workspace / "yuki-extensions"
    write(ext / "README.md", b"fixture\n")
    git(workspace, "init", "-q", "-b", "main", str(ext))
    git(ext, "add", ".")
    git(ext, "commit", "-q", "-m", "base")
    linked = base / "elsewhere/ext-linked"
    git(ext, "worktree", "add", "-q", "--detach", str(linked), "main")
    lock = {"repo": "yuki-core", "commit": commit, "files": {path: sha(data) for path, data in FIXTURE_TOOLS.items()}}
    shadow = base / "shadow"
    for path in ("inventory.py", "budget/__init__.py", "clean.py"):
        write(shadow / path, SHADOW)
    names = ("YUKI_CORE_ROOT", "YUKI_CORE_TOOLS_DIR", "YUKI_V4_POLICY_PATH", "YUKI_V4_ROOTS_PATH")
    saved = {name: os.environ.pop(name, None) for name in names}
    sys.path.insert(0, str(shadow))

    def loaded(repo):
        """What the fixture tools load() runs show, or the error it raised; they are forgotten after."""
        try:
            tools, error = attempt(lambda: core_tools.load(repo, lock))
            if error is not None:
                return None, error
            return {"who": (tools.inventory.WHO, tools.budget.WHO, tools.clean.WHO),
                    "sees": (tools.budget.SEES, tools.clean.SEES), "source": tools.budget.SOURCE,
                    "from": tools.source, "dir": tools.dir, "listed": sorted(p.name for p in tools.dir.iterdir()),
                    "policy": read(Path(os.environ["YUKI_V4_POLICY_PATH"])),
                    "roots": read(Path(os.environ["YUKI_V4_ROOTS_PATH"]))}, None
        finally:
            for name in ("inventory", "budget", "clean"):
                sys.modules.pop(name, None)

    locked = ("locked inventory", "locked budget", "locked clean")
    try:
        checks.equal("a linked worktree finds yuki-core beside its main checkout",
                     core_tools.core_root(linked).resolve(), core.resolve())
        checks.equal("the workspace is the folder holding the main checkout",
                     core_tools.workspace(linked).resolve(), workspace.resolve())
        files, _ = core_tools.locked_files(lock, linked)
        checks.equal("the locked commit's bytes are read, not yuki-core's working tree",
                     files["ci/v4/budget.py"], FIXTURE_TOOLS["ci/v4/budget.py"])
        first, error = loaded(linked)
        checks.check("the tools run the locked bytes, whatever a directory on the import path holds under their names",
                     error is None and first["who"] == locked
                     and first["sees"] == ("locked inventory", ("locked budget", "locked inventory"))
                     and first["source"].startswith("def walk"), detail=error)
        checks.check("the policy and roots are the locked bytes, alone in a directory the loader made",
                     first["policy"] == FIXTURE_TOOLS["ci/v4/budget-policy.json"]
                     and first["roots"] == FIXTURE_TOOLS["ci/v4/roots.json"]
                     and first["listed"] == ["budget-policy.json", "roots.json"] and base not in first["dir"].parents)
        carried = base / "carried"
        core_tools.materialize(carried, lock, linked)
        os.environ["YUKI_CORE_TOOLS_DIR"] = str(carried)
        again, error = loaded(base / "no-checkout")
        checks.check("a snapshot runs the carried copy, checked against the lock again, from another fresh directory",
                     error is None and again["who"] == locked and again["from"].startswith("carried")
                     and again["dir"] != first["dir"], detail=error)
        write(carried / "ci/v4/inventory.py", b'WHO = "tampered"\n')
        _, error = loaded(base / "no-checkout")
        checks.check("a carried file whose SHA-256 differs from the lock is refused", isinstance(error, core_tools.Refused),
                     detail=error)
        os.environ.pop("YUKI_CORE_TOOLS_DIR")
        _, error = attempt(lambda: core_tools.locked_files(
            dict(lock, files=dict(lock["files"], **{"ci/v4/budget.py": "0" * 64})), linked))
        checks.check("a committed file whose SHA-256 differs from the lock is refused", isinstance(error, core_tools.Refused),
                     detail=error)
    finally:
        sys.path.remove(str(shadow))
        for name, value in saved.items():
            os.environ.pop(name, None)
            if value is not None:
                os.environ[name] = value


RELEASED, CANDIDATE = b"released macos package\n", b"unpublished candidate\n"
RECEIPT, EXTRA = b'{"named": true}\n', b'{"named": "extra"}\n'
# What the fixture writes into ignored places; a cleanup keeps each of these or proves it regenerable.
OUTPUT = {
    ".ci-transfer/merged-wheel/dist/yuki_demo-1.1.0-py3-none-any.whl": b"an unpublished wheel\n",
    ".ci-transfer/named-receipt/.ci-transfer/receipt.json": RECEIPT,
    ".ci-transfer/named-extra/.ci-transfer/receipt.json": EXTRA,
    ".ci-transfer/named-extra/.ci-transfer/notes.json": b'{"unnamed": "beside a named receipt"}\n',
    ".ci-transfer/unique-receipt/.ci-transfer/receipt.json": b'{"only": "copy"}\n',
    ".ci-transfer/run-released/.yuki-source.json": b'{"commit": "fixture"}\n',
    ".ci-transfer/run-released/yuki-demo-1.0.0-macos.zip": RELEASED,
    ".ci-transfer/run-released/build.log": b"log\n",
    ".ci-transfer/run-candidate/.yuki-source.json": b'{"commit": "fixture"}\n',
    ".ci-transfer/run-candidate/yuki-demo-1.1.0-macos.zip": CANDIDATE,
    ".ci-transfer/run-candidate/build.log": b"log\n",
    ".ci-transfer/run-crate/.yuki-source.json": b'{"commit": "fixture"}\n',
    ".ci-transfer/run-crate/target/package/yuki-demo-1.1.0.crate": b"an unpublished crate\n",
    ".ci-transfer/run-crate/build.log": b"log\n",
    "artifacts/EXT-900/run/packages/yuki-demo-1.0.0-linux.zip": b"a package the Release names no hash for\n",
    "artifacts/EXT-900/run/work/only-receipt.json": b'{"only": "a receipt nobody names"}\n',
}
# What lands after the approved cleanup ran, partly where the plan once pointed.
LATER = {
    ".ci-transfer/run-released/.yuki-source.json": b'{"commit": "later"}\n',
    ".ci-transfer/run-released/notes.txt": b"written after the cleanup\n",
    ".ci-transfer/merged/.ci-transfer/new.json": b'{"new": true}\n',
    ".ci-transfer/run-late/.yuki-source.json": b'{"commit": "late"}\n',
    ".ci-transfer/run-late/yuki-demo-1.2.0-macos.zip": b"a later candidate\n",
}


def extension_fixture(base):
    """A small yuki-extensions whose user hides untracked files from git status: one Release record that
    vouches for a package and one of each gap, a progress document on origin/main naming two receipts,
    worktrees of the four kinds inside its transfer space, and CI runs and artifacts output holding
    packages and files nothing recognizes. Returns the repository and its Release registry."""
    repo = base / "yuki-extensions"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "status.showUntrackedFiles", "no")
    write(repo / ".gitignore", b".ci-transfer/\nartifacts/**/work/\nartifacts/**/packages/\ndist/\n")
    write(repo / "src.txt", b"source\n")
    write(repo / "artifacts/EXT-900/run/manifest.json", b'{"tracked": "evidence"}\n')
    built = {"source_commit": "1" * 40, "sdk": {"rust": "1.0.0"},
             "host": {"tag": "plugin-base-v1.0.0", "source_commit": "2" * 40}}
    records = {
        "plugin/demo/v1.0.0": dict(built, published=True, asset_sha256={"yuki-demo-1.0.0-macos.zip": sha(RELEASED),
                                                                         "SHA256SUMS": sha(b"sums\n")}),
        # A draft states the candidate's exact bytes, but no published Release holds them.
        "plugin/demo/v1.1.0": dict(built, published=False, asset_sha256={"yuki-demo-1.1.0-macos.zip": sha(CANDIDATE)}),
        "plugin/demo/v1.2.0": dict(built, published=True, assets=[{"name": "yuki-demo-1.2.0-linux.zip", "sha256": sha(b"one"),
                                                                     "digest": "sha256:" + sha(b"another")}]),
        "plugin/demo/v1.3.0": dict(built, published=True, host=None,
                                   asset_sha256={"yuki-demo-1.3.0-linux.zip": sha(b"built for no stated Host")}),
        "plugin/demo/v0.9.0": dict(built, published=True),
    }
    releases = {}
    for tag, record in records.items():
        releases[tag] = f"compat/demo-{tag.rpartition('/v')[2]}/release.lock.json"
        write(repo / releases[tag], json.dumps(dict(record, tag=tag), indent=1).encode())
    write(repo / "docs/implementation-progress.md", "".join(
        f"**{card} fixture.** 回條 `.ci-transfer/{tree}/.ci-transfer/receipt.json` SHA-256 `{sha(data)}`。\n"
        for card, tree, data in (("EXT-900", "named-receipt", RECEIPT), ("EXT-901", "named-extra", EXTRA))).encode())
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "base")
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    transfer = repo / ".ci-transfer"
    for name in ("merged", "merged-wheel", "dirty", "named-receipt", "named-extra", "unique-receipt"):
        git(repo, "worktree", "add", "-q", "--detach", str(transfer / name), "main")
    git(repo, "worktree", "add", "-q", "-b", "side", str(transfer / "unmerged"), "main")
    write(transfer / "unmerged/src.txt", b"side work\n")
    git(transfer / "unmerged", "commit", "-q", "-am", "side work")
    write(transfer / "dirty/src.txt", b"an edit nobody committed\n")
    for path, data in OUTPUT.items():
        write(repo / path, data)
    return repo, releases


def by_name(plan):
    return {Path(action["path"]).name: action for action in plan["actions"]
            if action["kind"] not in ("source", "git-metadata")}


def cleanup_fixture(checks, tools, phase0, base):
    inventory, clean = tools.inventory, tools.clean
    repo, releases = extension_fixture(base)
    release_map = phase0.release_map(repo, releases)
    rows = {row["tag"]: row for row in release_map["releases"]}
    checks.check("a published Release that states its tuple vouches for the package bytes it states",
                 rows["plugin/demo/v1.0.0"].get("decision") == "recoverable"
                 and rows["plugin/demo/v1.0.0"]["packages"] == {"yuki-demo-1.0.0-macos.zip": sha(RELEASED)}, "release-hash")
    checks.equal("every Release is mapped, a record with a gap beside the rest", sorted(rows), sorted(releases), "release-hash")
    for tag, gap in (("plugin/demo/v1.1.0", "draft"), ("plugin/demo/v1.2.0", "disagree"), ("plugin/demo/v1.3.0", "Host"),
                     ("plugin/demo/v0.9.0", "original package hash")):
        checks.check(f"{tag}'s record names its gap ({gap}) and its candidates stay", rows[tag].get("decision") == "keep"
                     and any(gap in problem for problem in rows[tag]["problems"]), "release-hash", rows[tag]["problems"])
    units, plan, packages = phase0.plan_repo(inventory, repo, release_map, kept=[], probe=quiet)
    actions = by_name(plan)
    checks.equal("a clean merged worktree goes through git", actions["merged"]["action"], "git worktree remove",
                 "worktree-kinds")
    checks.check("an unmerged worktree is kept", actions["unmerged"]["action"] == "keep"
                 and "unmerged" in actions["unmerged"]["reasons"], "worktree-kinds")
    checks.check("a dirty worktree is kept", actions["dirty"]["action"] == "keep"
                 and "dirty" in actions["dirty"]["reasons"], "worktree-kinds")
    named = actions["named-receipt"]
    checks.check("a worktree holding only a named receipt extracts it before git removes the worktree",
                 named["action"] == "extract-preserved-then-git worktree remove"
                 and [r["state"] for r in named["preserve"]] == ["verified"], "worktree-kinds")
    checks.check("a worktree holding only a receipt nobody names waits for review",
                 actions["unique-receipt"]["action"] == "review", "worktree-kinds")
    checks.equal("a worktree holding a named receipt and a file nobody names waits for review",
                 actions["named-extra"]["action"], "review", "worktree-kinds")
    checks.equal("a package a published Release states the exact bytes of may go with its run",
                 actions["run-released"]["action"], "delete", "release-hash")
    for name, why in (("run-candidate", "a candidate only a draft record states"),
                      ("run-crate", "a crate under a run's target/package"),
                      ("packages", "a package its Release record states no hash for"),
                      ("merged-wheel", "a merged worktree whose ignored output holds an unpublished wheel, "
                                       "though git status hides untracked files there")):
        checks.check(why + " keeps its unit", actions[name]["action"] == "keep"
                     and phase0.UNIQUE in actions[name]["reasons"], "release-hash", actions[name]["action"])
    checks.equal("artifacts output holding a receipt nobody names waits for review", actions["work"]["action"], "review")
    recoverable = [p for p in packages if p["decision"] == "recoverable"]
    checks.check("the recoverable package's thin receipt names its Release and its source tuple",
                 len(recoverable) == 1 and recoverable[0]["release"] == "plugin/demo/v1.0.0"
                 and recoverable[0]["tuple"]["source_commit"] == "1" * 40, "release-hash")
    checks.equal("every other package is kept as the only copy",
                 sorted(Path(p["path"]).name for p in packages if p["decision"] == "keep"),
                 ["yuki-demo-1.0.0-linux.zip", "yuki-demo-1.1.0-macos.zip", "yuki-demo-1.1.0.crate",
                  "yuki_demo-1.1.0-py3-none-any.whl"], "release-hash")

    host = {"name": "fixture", "repos": {"extensions": repo}, "controlled_root": base / "controlled",
            "env_root": base / "environment", "protected": [], "toolchains": [], "archive": base / "archive"}
    plan_path = base / "plan.json"
    plan_path.write_bytes(json.dumps(plan, indent=2).encode())
    approved = sha(plan_path.read_bytes())
    first = clean.apply(plan_path, approved, host, apply=True, probe=quiet)
    results = {Path(a["path"]).name: a["result"] for a in first["actions"]}
    transfer = repo / ".ci-transfer"
    checks.check("the approved cleanup removes the merged worktree and the released run",
                 results.get("merged") == "applied" and not (transfer / "merged").exists()
                 and not (transfer / "run-released").exists(), "replay")
    archived = host["archive"] / approved[:16] / repo.name / ".ci-transfer/named-receipt/.ci-transfer/receipt.json"
    checks.check("the named receipt reaches the archive with its digest before its worktree goes",
                 not (transfer / "named-receipt").exists() and read(archived) == RECEIPT, "worktree-kinds")
    kept = {path: data for path, data in OUTPUT.items()
            if not path.startswith((".ci-transfer/run-released/", ".ci-transfer/named-receipt/"))}
    kept.update({".ci-transfer/unmerged/src.txt": b"side work\n", ".ci-transfer/dirty/src.txt": b"an edit nobody committed\n"})
    checks.equal("everything the plan did not remove keeps its bytes", {p: read(repo / p) for p in kept}, kept)

    git(repo, "worktree", "add", "-q", "--detach", str(transfer / "merged"), "main")
    for path, data in LATER.items():
        write(repo / path, data)
    second = clean.apply(plan_path, approved, host, apply=True, probe=quiet)
    checks.check("replaying the approved plan applies nothing a second time",
                 not any(a["result"] == "applied" for a in second["actions"]) and second["freed_bytes"] == 0, "replay")
    after = {**kept, **LATER}
    checks.equal("replaying the approved plan leaves every byte written since, and everything kept, in place",
                 {p: read(repo / p) for p in after}, after, "replay")
    _, again, _ = phase0.plan_repo(inventory, repo, release_map, kept=[], probe=quiet)
    later = by_name(again)
    checks.equal("a second plan removes none of the data written since the cleanup",
                 {name: later[name]["action"] for name in ("run-released", "merged", "run-late", "work")},
                 {"run-released": "review", "merged": "review", "run-late": "keep", "work": "review"}, "replay")
    checks.check("a second plan keeps the later candidate as the only copy", phase0.UNIQUE in later["run-late"]["reasons"],
                 "replay")
    replay = {"first": {k: v for k, v in sorted(results.items())}, "second": sorted({a["result"] for a in second["actions"]})}
    return replay, repo, release_map


def gate_fixture(checks, tools, phase0, repo, release_map, base):
    """Units inventory would reclaim that the gate still holds back: one whose name is not UTF-8,
    checkouts git cannot list or lists edits in, and a path nothing can be read at."""
    inventory = tools.inventory

    def reclaimable(path, kind):
        return inventory.portable(inventory.unit(path, kind, "reclaimable"))

    run = base / "raw-run"
    write(run / "only.zip", b"the only copy of a package\n")
    item = reclaimable(run, "ci-run")
    # inventory writes a name that is not UTF-8 as escaped text and keeps its exact bytes in path_hex
    item.update(path=item["path"] + "\\xff", path_hex=os.fsencode(str(run)).hex())
    phase0.retain(inventory, [item], release_map)
    checks.check("a unit is searched at the bytes the executor removes, not at its escaped name",
                 item["classification"] == "keep" and phase0.UNIQUE in item["reasons"], "release-hash")
    broken = base / "broken-checkout"
    write(broken / ".git", f"gitdir: {base / 'absent'}\n".encode())
    for why, item in (("git cannot list", reclaimable(broken, "worktree")),
                      ("git lists an edit in", reclaimable(repo / ".ci-transfer/dirty", "worktree")),
                      ("nothing can be read at", reclaimable(base / "gone", "ci-run"))):
        phase0.retain(inventory, [item], release_map)
        checks.equal(f"a unit the plan would remove waits for review when {why} it", item["classification"],
                     "needs_review", "worktree-kinds")


def host_fixture(checks, tools, phase0, repo, release_map, base):
    """This host's part of the card on fixture hosts: inside the build slot, inherited from a holder,
    while another card holds it, with the extensions checkout missing or unreadable, and on a host
    that registers none. The fixture's own lock stands for the host's."""
    budget = tools.budget
    policy = budget.load_policy()
    quick = dict(policy, lease=dict(policy["lease"], wait_seconds=1))
    lock, controlled = base / "lock", base / "controlled"
    controlled.mkdir(parents=True)
    broken = base / "broken-checkout"
    write(broken / ".git", f"gitdir: {base / 'absent'}\n".encode())
    seen = []

    def cfg(**repos):
        return {"name": "fixture", "repos": repos, "lock": lock, "controlled_root": controlled, "env_root": controlled,
                "measured": [str(controlled)], "protected": [], "toolchains": [], "archive": base / "archive"}

    def observe(_):
        seen.append(("observe", slot_event(lock)))
        return 1

    def probe(paths):
        seen.append(("inventory", slot_event(lock)))
        return quiet(paths)

    def host(config):
        seen.clear()
        result, error = attempt(lambda: host_section(checks, tools, phase0, config, quick, repo, release_map,
                                                     observe=observe, probe=probe))
        return (result or {}).get("steady") or {}, error

    inherited = os.environ.pop("YUKI_V4_LEASE", None)  # this run's own slot is not the fixture's
    try:
        steady, error = host(cfg(core=repo))
        checks.check("a host that registers no extensions checkout takes no slot and is not observed",
                     error is None and steady.get("observed") is False and steady.get("total_bytes", 0) is None
                     and steady.get("card_status") == "NOT_OBSERVED_HERE" and seen == [] and slot_event(lock) is None,
                     detail=error)
        steady, error = host(cfg(extensions=repo))
        checks.check("the inventory and the observation run while this card holds the host's build slot",
                     error is None and steady.get("card_status") == "STEADY" and [k for k, _ in seen] == ["inventory", "observe"]
                     and {event for _, event in seen} == {(phase0.OWNER, "acquired")}
                     and slot_event(lock) == (phase0.OWNER, "released"), detail=error or seen)
        other = budget.Lease(lock, "desktop:DESK-001", policy)
        other.acquire(timeout=0)
        try:
            steady, error = host(cfg(extensions=repo))
        finally:
            other.release()
        checks.check("while another card holds the build slot nothing is inventoried or observed and the card is not steady",
                     error is None and steady.get("card_status") == "NOT_STEADY" and steady.get("blockers") and seen == [],
                     detail=error or seen)
        def with_token(token):
            """The judgement of a run started with token in YUKI_V4_LEASE, what it measured, and the slot's
            last log entry after it."""
            os.environ["YUKI_V4_LEASE"] = token
            try:
                steady, error = host(cfg(extensions=repo))
            finally:
                os.environ.pop("YUKI_V4_LEASE")
            return steady, error, list(seen), slot_event(lock)

        # A driver such as yuki-core's on hjw takes the slot, then starts the card with its token.
        suite = budget.Lease(lock, "core:suite", policy)
        suite.acquire(timeout=0)
        try:
            joined = with_token(suite.token)
            foreign = with_token(uuid.uuid4().hex)
        finally:
            suite.release()
        stale = with_token(suite.token)
        steady, error, measured, last = joined
        checks.check("a run started with the live slot's token joins that slot instead of waiting on it",
                     error is None and steady.get("card_status") == "STEADY"
                     and steady.get("slot") == {"slot": "inherited", "holder": "core:suite"}
                     and measured == [("inventory", ("core:suite", "acquired")), ("observe", ("core:suite", "acquired"))]
                     and last == ("core:suite", "acquired"), detail=error or (steady.get("slot"), measured, last))
        for why, (steady, error, measured, last), after in (("foreign", foreign, ("core:suite", "acquired")),
                                                             ("stale", stale, ("core:suite", "released"))):
            checks.check(f"a {why} token is refused: no slot is taken, nothing is measured and the card is not steady",
                         error is None and steady.get("card_status") == "NOT_STEADY"
                         and (steady.get("slot") or {}).get("slot") == "unavailable" and measured == [] and last == after,
                         detail=error or (steady.get("slot"), measured, last))
        for why, place in (("missing", base / "absent-extensions"), ("one git cannot read", broken)):
            steady, error = host(cfg(extensions=place))
            checks.check(f"a registered extensions checkout that is {why} is a missing root with a to-do, not a crash",
                         error is None and steady.get("card_status") == "NOT_STEADY" and seen == []
                         and [m["root"] for m in steady.get("missing_roots", []) if m.get("to_do")] == [str(place)],
                         detail=error or steady)
    finally:
        if inherited is not None:
            os.environ["YUKI_V4_LEASE"] = inherited


def reconciliation_fixture(checks, inventory, phase0):
    text = ("**EXT-900 整卡驗收通過。** 擴展整卡 5／68。\n"
            "**EXT-902 已按範圍通過。** 正式 4／68。\n"
            "**EXT-900 公開基底驗收通過。** 正式 3／68。\n"
            "早期記錄，正式 2／68。\n")
    registry = [{"id": card, "status": status, "historically_completed": True}
                for card, status in (("EXT-001", "DONE"), ("EXT-002", "DONE"), ("EXT-900", "DONE"),
                                     ("EXT-902", "RETIRED"))]
    result = phase0.reconcile(inventory, text, ["EXT-001", "EXT-002"], registry)
    checks.equal("the summary claim is kept as written", result["original_claim"], 5, "ext028-once")
    checks.equal("a card accepted twice counts once", result["unique_ids"],
                 ["EXT-001", "EXT-002", "EXT-900", "EXT-902"], "ext028-once")
    checks.equal("the second acceptance is named as the duplicate", result["duplicates"], ["EXT-900"], "ext028-once")
    checks.equal("a retired card stays a completed ID but not an active one", result["active_done"],
                 ["EXT-001", "EXT-002", "EXT-900"], "ext028-once")
    checks.check("every counted slot keeps its reason when it differs",
                 len(result["slots"]) == 5 and [s["counted"] for s in result["slots"]] == [True] * 4 + [False]
                 and all(s.get("reason") for s in result["slots"] if not s["counted"] or s["status"] != "DONE"),
                 "ext028-once")
    headless, error = attempt(lambda: phase0.reconcile(inventory, "早期記錄，正式 3／68。\n正式 2／68。\n",
                                                       ["EXT-001", "EXT-002"], registry))
    checks.check("an increment no card heading names stays a raw slot with its reason, outside the unique IDs",
                 error is None and headless["unique_ids"] == ["EXT-001", "EXT-002"]
                 and [(s["card"], s["counted"]) for s in headless["slots"]] == [("EXT-001", True), ("EXT-002", True),
                                                                               (None, False)]
                 and bool(headless["slots"][2].get("reason")) and len(headless["problems"]) == 1, "ext028-once",
                 detail=error)


# ---------------------------------------------------------------- real sources

def core_contract(checks, core_tools, root):
    lock = core_tools.read_lock()
    checks.equal("the lock pins yuki-core at the CORE-059/060 commit", (lock["repo"], lock["commit"]),
                 ("yuki-core", CORE_COMMIT))
    closure = {"ci/v4/budget.py", "ci/v4/inventory.py", "ci/v4/budget-policy.json", "ci/v4/roots.json"}
    checks.check("the lock covers budget.py's import closure, the policy and the roots",
                 closure <= set(lock["files"]))
    forked = [p for p in ("ci/v4/budget-policy.json", "ci/v4/roots.json", "ci/v4/budget.py", "ci/v4/inventory.py")
              if (root / p).exists()]
    checks.equal("this repository keeps no forked copy of yuki-core's K16 sources", forked, [])
    return lock


def real_reconciliation(checks, tools, phase0, root):
    registry = json.loads(tools.files["docs/taskbook/v4.1/audit/card-registry.json"])
    text = (root / "docs/implementation-progress.md").read_text(encoding="utf-8")
    baseline = phase0.baseline_cards(root)
    result = phase0.reconcile(tools.inventory, text, baseline, registry)
    checks.equal("the original summary claimed 17", result["original_claim"], 17)
    checks.equal("the count started from the seven cards of the signed web-fetch snapshot", len(baseline), 7)
    checks.equal("16 distinct completed IDs", result["unique_count"], 16)
    checks.check("EXT-029 is among them", "EXT-029" in result["unique_ids"])
    checks.equal("15 are active DONE", result["active_done_count"], 15)
    checks.equal("EXT-029 is the retired one", result["retired"], ["EXT-029"])
    checks.equal("EXT-028's two acceptances count once", result["duplicates"], ["EXT-028"])
    checks.check("the IDs agree with yuki-core's card registry", result["registry_agrees"])
    checks.check("all 17 original slots are kept, each differing one with its reason",
                 len(result["slots"]) == 17 and all(s.get("reason") for s in result["slots"]
                                                    if not s["counted"] or s["status"] != "DONE"))
    checks.equal("no increment is left uncredited", result["problems"], [])
    return result


def real_release_map(checks, phase0, root):
    release_map = phase0.release_map(root)
    rows = {row["tag"]: row for row in release_map["releases"]}
    checks.check("every published release under releases/ has a row", set(phase0.own_releases(root)) <= set(rows))
    checks.check("a Release vouches for its packages exactly when its record has no gap",
                 all((row["decision"] == "recoverable") == (not row["problems"]) for row in rows.values()))
    checks.equal("the only gap is Telegram v0.1.0's unstated Host, so its packages stay wherever they are",
                 {tag: row["problems"] for tag, row in rows.items() if row["problems"]},
                 {"plugin/telegram/v0.1.0": ["the record states no Host"]})
    return release_map


def committed_plan(checks, clean, root):
    path = root / "ci/v4/cleanup-plan.json"
    checks.check("ci/v4/cleanup-plan.json is committed", path.is_file())
    plan = json.loads(path.read_text(encoding="utf-8"))
    checks.check("the committed plan is a dry run that deleted nothing",
                 plan.get("evidence_only") is True and plan.get("dry_run") is True and plan.get("deleted_bytes") == 0)
    refused = False
    try:
        clean.load_plan(path)
    except clean.Refused:
        refused = True
    checks.check("clean.py refuses to apply the committed evidence copy", refused)
    absolute = re.compile(r"^(/|[A-Za-z]:[\\/])")
    checks.equal("the committed plan names paths only through {workspace} and {home}",
                 [s for s in strings(plan) if absolute.match(s)][:3], [])
    going = [a for a in plan["actions"] if a["action"] not in ("keep", "review")]
    checks.check("the committed plan removes no unique package and no unextracted receipt",
                 not any("unique_package_without_release_hash" in a["reasons"] for a in going)
                 and all(r["state"] in ("verified", "present", "dir", "tracked") for a in going for r in a["preserve"]))
    return {"sha256": sha(path.read_bytes()), "actions": len(plan["actions"]), "removals": len(going)}


def host_plan(checks, tools, phase0, cfg, main, release_map, probe=None, accepted=None):
    """This host's dry-run plan for the extensions checkout roots.json registers, with every receipt
    the progress document names traced to where its bytes are now."""
    budget, inventory = tools.budget, tools.inventory
    name = cfg["name"]
    repo = cfg["repos"]["extensions"]
    checks.equal(f"{name}: roots.json's extensions repository is this checkout's main checkout",
                 inventory.norm(repo), inventory.norm(main))
    kept = [*cfg["protected"], *cfg["toolchains"], cfg["archive"]]
    units, plan, packages = phase0.plan_repo(inventory, repo, release_map, kept=kept, accepted_gaps=accepted, probe=probe)
    checks.check(f"{name}: the host plan is a dry run", plan["dry_run"] is True and plan["deleted_bytes"] == 0)
    going = [a for a in plan["actions"] if a["action"] not in ("keep", "review")]
    held = {inventory.norm(Path(u["path"])) for u in units if u["classification"] != "reclaimable"}
    held |= {inventory.norm(Path(p)) for p in kept}
    covering = held | {parent for path in held for parent in path.parents}
    targets = {inventory.norm(Path(a["path"]).parent / m) if a.get("members") else inventory.norm(Path(a["path"]))
               for a in going for m in (a.get("members") or [None])}
    checks.check(f"{name}: the host plan reclaims no kept or unreviewed path, nor a directory holding one",
                 not targets & covering)
    unique = {inventory.norm(Path(p["unit"])) for p in packages if p["decision"] == "keep"}
    checks.check(f"{name}: no unit holding a package without a Release hash is planned to go",
                 not unique & {inventory.norm(Path(a["path"])) for a in going})
    trees = inventory.worktrees(repo)
    checks.check(f"{name}: git lists the registered worktrees", trees is not None)
    planned = {inventory.norm(Path(a["path"])): a for a in plan["actions"] if a["kind"] == "worktree"}
    checks.equal(f"{name}: every registered worktree has its own action", set(planned),
                 {inventory.norm(Path(w["worktree"])) for w in trees})
    checks.check(f"{name}: a dirty, unmerged or untracked worktree is never planned to go",
                 all(a["action"] in ("keep", "review") for a in planned.values()
                     if {"dirty", "unmerged", "untracked"} & set(a["reasons"])))
    rounds = phase0.prior_rounds(json.loads(tools.files[phase0.LEDGER]))
    archives = [budget.expand(w["archive"], tools.workspace) for w in rounds]
    receipts = phase0.receipt_sources(inventory, plan, repo, archives)
    named = {(r["repo"], r["path"]) for a in plan["actions"] for r in a["preserve"] if r["state"] == "missing"}
    checks.equal(f"{name}: every receipt missing from the checkout is traced to git, an archive round or nowhere",
                 {(r["repo"], r["path"]) for r in receipts}, named)
    return units, plan, packages, receipts


def host_section(checks, tools, phase0, cfg, policy, main, release_map, observe=None, probe=None, accepted=None):
    """This host's part of the card: the extensions checkout's dry-run plan and the K16 steady judgement,
    both inside the host's build slot, so no other card moves files while they are measured. A host whose
    roots.json registers no extensions checkout takes no slot and is not observed here."""
    budget, inventory = tools.budget, tools.inventory
    result = {"before": {"registered": "extensions" in cfg["repos"]}, "plan": None, "packages": []}
    if not result["before"]["registered"]:
        result["before"]["reason"] = f"roots.json registers no extensions checkout on host {cfg['name']}"
        result["steady"] = phase0.unobserved(cfg)
        return result
    with phase0.build_slot(budget, cfg, policy) as (slot, held):
        result["before"]["slot"] = slot
        problem = None if "blocker" in slot else phase0.checkout_problem(inventory, cfg["repos"]["extensions"])
        if problem:
            result["before"]["checkout_problem"] = problem
        elif "blocker" not in slot:
            units, plan, packages, receipts = host_plan(checks, tools, phase0, cfg, main, release_map, probe, accepted)
            result.update(plan=plan, packages=packages)
            result["before"].update(phase0.inventory_summary(units, plan, packages, receipts))
        result["steady"] = phase0.steady(budget, inventory, cfg, policy, slot, held, observe)
    return result


def run(root, output):
    checks = Checks()
    work = output / "work"
    try:
        sys.path.insert(0, str(root / "ci/v4"))
        checks.check("ci/v4/core-tools.lock.json exists", (root / "ci/v4/core-tools.lock.json").is_file())
        import core_tools
        import phase0
        lock = core_contract(checks, core_tools, root)
        contract_fixture(checks, core_tools, work / "contract")
        tools = core_tools.load()
        checks.check("budget, inventory and clean are the locked modules, bound to one another",
                     tools.budget.inventory is tools.inventory and tools.clean.budget is tools.budget
                     and tools.clean.inventory is tools.inventory
                     and all(sys.modules[name] is getattr(tools, name) for name in ("budget", "inventory", "clean")))
        budget, inventory = tools.budget, tools.inventory
        policy = budget.load_policy()
        checks.equal("the shared policy's hard line is H", policy["hard_limit_bytes"], 3221225472)
        places = [("{home}", Path.home())] + ([("{workspace}", tools.workspace)] if tools.workspace else [])
        private = {form for place in [output, Path.home(), *([tools.workspace] if tools.workspace else [])]
                   for form in (str(place), place.as_posix())}

        def emit(name, value):
            """Evidence as it is published: host paths through placeholders, checked to name none."""
            value = inventory.published(value, places)
            checks.check(name + " names no host path", not any(p in s for s in strings(value) for p in private))
            (output / name).write_bytes((json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode())
            return value

        emit("core-tools.json", {"lock": lock, "source": tools.source, "verified_files": sorted(lock["files"])})
        replay, fixture_repo, fixture_map = cleanup_fixture(checks, tools, phase0, work / "cleanup")
        emit("fixture-replay.json", replay)
        gate_fixture(checks, tools, phase0, fixture_repo, fixture_map, work / "gate")
        host_fixture(checks, tools, phase0, fixture_repo, fixture_map, work / "host")
        reconciliation_fixture(checks, inventory, phase0)
        emit("unique-card-reconciliation.json", real_reconciliation(checks, tools, phase0, root))
        release_map = real_release_map(checks, phase0, root)

        cfg = budget.host(budget.load_roots(), None, tools.workspace)
        accepted = os.environ.get("YUKI_V4_ACCEPTED_GAPS")
        accepted = json.loads(Path(accepted).read_text(encoding="utf-8")) if accepted else None
        host = host_section(checks, tools, phase0, cfg, policy, core_tools.main_checkout(root), release_map,
                            accepted=accepted)
        before, plan = host["before"], host["plan"]
        if plan is not None:
            native = work / "cleanup-plan.native.json"
            native.write_bytes((json.dumps(plan, indent=2, ensure_ascii=False) + "\n").encode())
            emit("cleanup-plan.json", inventory.evidence_plan(plan, places))
            before["native_plan"] = {"sha256": sha(native.read_bytes()), "where": "work/cleanup-plan.native.json"}
        emit("release-retention-map.json", dict(release_map, local_packages=host["packages"]))
        steady = emit("k16-observation.json", host["steady"])
        checks.check("steady is signed only from a reading inside the build slot, at or under H, with every root present",
                     steady["steady"] == (steady["total_bytes"] is not None
                                          and steady["total_bytes"] <= policy["hard_limit_bytes"]
                                          and not steady["missing_roots"]
                                          and (steady.get("slot") or {}).get("slot") in ("taken", "inherited")))
        committed = committed_plan(checks, tools.clean, root)
        receipt = {
            "status": "PASS", "card_status": steady["card_status"],
            "card": CARD, "host": cfg["name"], "measured_at": datetime.datetime.now(datetime.timezone.utc)
            .isoformat(timespec="seconds"), "dry_run": True, "deleted_bytes": 0,
            "core_tools": {"commit": lock["commit"], "source": tools.source},
            "diagnosis": phase0.DIAGNOSIS, "prior_rounds": phase0.prior_rounds(json.loads(tools.files[phase0.LEDGER])),
            "extensions": before, "committed_plan": committed, "steady": steady}
        checks.equal("the receipt claims no deletion this card did not make", receipt["deleted_bytes"], 0)
        receipt = inventory.published(receipt, places)
        checks.check("extensions-cleanup-before-after.json names no host path",
                     not any(p in s for s in strings(receipt) for p in private))
        return "extensions-cleanup-before-after.json", receipt
    finally:
        (output / "assertions.json").write_bytes((json.dumps(checks.rows, indent=2, ensure_ascii=False) + "\n").encode())
        delta = {clause: {"requirement": text, "checks": [r for r in checks.rows if r.get("k00") == clause]}
                 for clause, text in K00.items()}
        (output / "v4-delta-assertions.json").write_bytes((json.dumps(delta, indent=2, ensure_ascii=False) + "\n").encode())
