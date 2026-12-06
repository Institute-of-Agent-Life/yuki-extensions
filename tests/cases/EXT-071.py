"""EXT-071 Phase 0: plan the cleanup of this repository's regenerable output as a dry run that keeps
every package no Release vouches for, and count the completed cards by unique ID.

The K00 fixtures run first on every platform: the four kinds of worktree, a candidate whose Release
states no original hash, an approved cleanup replayed over new data, and a card accepted twice. Then
the real sources: yuki-core's tools at the locked commit, the unique-card reconciliation, the Release
retention map, the committed dry-run plan, this host's plan where roots.json registers this
repository, and the K16 steady judgement over every root of the host. Nothing outside the fixtures
is deleted."""

import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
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
            raise AssertionError(name + ("" if detail is None else f": {detail}"))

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


# ---------------------------------------------------------------- K00 fixtures

def contract_fixture(checks, core_tools, base):
    """The wrapper reads yuki-core at the locked commit, never its working tree, from a linked worktree
    too, and refuses a carried copy whose bytes differ from the lock."""
    workspace = base / "workspace"
    core = workspace / "yuki-core"
    write(core / "ci/v4/tool.py", b"COMMITTED = True\n")
    git(core.parent, "init", "-q", "-b", "main", str(core))
    git(core, "add", ".")
    git(core, "commit", "-q", "-m", "tools")
    commit = subprocess.run(["git", "-C", str(core), "rev-parse", "HEAD"], capture_output=True, text=True,
                            check=True).stdout.strip()
    write(core / "ci/v4/tool.py", b"COMMITTED = False  # an edit in yuki-core's working tree\n")
    ext = workspace / "yuki-extensions"
    write(ext / "README.md", b"fixture\n")
    git(workspace, "init", "-q", "-b", "main", str(ext))
    git(ext, "add", ".")
    git(ext, "commit", "-q", "-m", "base")
    linked = base / "elsewhere/ext-linked"
    git(ext, "worktree", "add", "-q", "--detach", str(linked), "main")
    lock = {"repo": "yuki-core", "commit": commit, "files": {"ci/v4/tool.py": sha(b"COMMITTED = True\n")}}
    saved = {name: os.environ.pop(name, None) for name in ("YUKI_CORE_ROOT", "YUKI_CORE_TOOLS_DIR")}
    try:
        checks.equal("a linked worktree finds yuki-core beside its main checkout",
                     core_tools.core_root(linked).resolve(), core.resolve())
        checks.equal("the workspace is the folder holding the main checkout",
                     core_tools.workspace(linked).resolve(), workspace.resolve())
        files, _ = core_tools.locked_files(lock, linked)
        checks.equal("the locked commit's bytes are read, not yuki-core's working tree",
                     files["ci/v4/tool.py"], b"COMMITTED = True\n")
        carried = base / "carried"
        core_tools.materialize(carried, lock, linked)
        os.environ["YUKI_CORE_TOOLS_DIR"] = str(carried)
        files, source = core_tools.locked_files(lock, base / "no-checkout")
        checks.check("a snapshot reads the carried copy and checks it again", files["ci/v4/tool.py"]
                     == b"COMMITTED = True\n" and source.startswith("carried"))
        write(carried / "ci/v4/tool.py", b"COMMITTED = 1\n")
        refused = False
        try:
            core_tools.locked_files(lock, base / "no-checkout")
        except core_tools.Refused:
            refused = True
        checks.check("a carried file whose SHA-256 differs from the lock is refused", refused)
        os.environ.pop("YUKI_CORE_TOOLS_DIR")
        refused = False
        try:
            core_tools.locked_files(dict(lock, files={"ci/v4/tool.py": "0" * 64}), linked)
        except core_tools.Refused:
            refused = True
        checks.check("a committed file whose SHA-256 differs from the lock is refused", refused)
    finally:
        for name, value in saved.items():
            os.environ.pop(name, None)
            if value is not None:
                os.environ[name] = value


def extension_fixture(base):
    """A small yuki-extensions: a tracked Release record, a progress document on origin/main naming one
    receipt, worktrees of the four kinds inside its transfer space, and three packages in regenerable
    output. Returns the repository, its Release registry and what each part holds."""
    repo = base / "yuki-extensions"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    write(repo / ".gitignore", b".ci-transfer/\nartifacts/**/work/\nartifacts/**/packages/\ndist/\n")
    write(repo / "src.txt", b"source\n")
    write(repo / "artifacts/EXT-900/run/manifest.json", b'{"tracked": "evidence"}\n')
    released = b"released macos package\n"
    record = {"tag": "plugin/demo/v1.0.0", "source_commit": "1" * 40, "sdk": {"rust": "1.0.0"},
              "host": {"tag": "plugin-base-v1.0.0", "source_commit": "2" * 40},
              "asset_sha256": {"yuki-demo-1.0.0-macos.zip": sha(released), "SHA256SUMS": sha(b"sums\n")}}
    write(repo / "compat/demo-1.0.0/release.lock.json", json.dumps(record, indent=1).encode())
    receipt = b'{"named": true}\n'
    write(repo / "docs/implementation-progress.md",
          ("**EXT-900 fixture.** 回條 `.ci-transfer/named-receipt/.ci-transfer/receipt.json` SHA-256 "
           f"`{sha(receipt)}`。\n").encode())
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "base")
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    transfer = repo / ".ci-transfer"
    for name in ("merged", "merged-wheel", "dirty", "named-receipt", "unique-receipt"):
        git(repo, "worktree", "add", "-q", "--detach", str(transfer / name), "main")
    git(repo, "worktree", "add", "-q", "-b", "side", str(transfer / "unmerged"), "main")
    write(transfer / "unmerged/src.txt", b"side work\n")
    git(transfer / "unmerged", "commit", "-q", "-am", "side work")
    write(transfer / "dirty/src.txt", b"an edit nobody committed\n")
    # A wheel is build output to inventory, so git would take it with an otherwise clean worktree.
    write(transfer / "merged-wheel/dist/yuki_demo-1.1.0-py3-none-any.whl", b"an unpublished wheel\n")
    write(transfer / "named-receipt/.ci-transfer/receipt.json", receipt)
    write(transfer / "unique-receipt/.ci-transfer/receipt.json", b'{"only": "copy"}\n')
    for run, package, data in (("run-released", "yuki-demo-1.0.0-macos.zip", released),
                               ("run-candidate", "yuki-demo-1.1.0-macos.zip", b"unpublished candidate\n")):
        write(transfer / run / ".yuki-source.json", b'{"commit": "fixture"}\n')
        write(transfer / run / package, data)
        write(transfer / run / "build.log", b"log\n")
    write(repo / "artifacts/EXT-900/run/packages/yuki-demo-1.0.0-linux.zip", b"a package the Release names no hash for\n")
    return repo, {"plugin/demo/v1.0.0": "compat/demo-1.0.0/release.lock.json"}, receipt


def by_name(plan):
    return {Path(action["path"]).name: action for action in plan["actions"]
            if action["kind"] not in ("source", "git-metadata")}


def cleanup_fixture(checks, tools, phase0, base):
    inventory, clean = tools.inventory, tools.clean
    repo, releases, receipt = extension_fixture(base)
    release_map = phase0.release_map(repo, releases)
    checks.equal("the fixture Release states one original package hash",
                 release_map["releases"][0]["packages"], {"yuki-demo-1.0.0-macos.zip": sha(b"released macos package\n")})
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
    checks.equal("a package whose exact bytes a Release states may go with its run",
                 actions["run-released"]["action"], "delete", "release-hash")
    for name, why in (("run-candidate", "an unpublished candidate"),
                      ("packages", "a package its Release record states no hash for"),
                      ("merged-wheel", "a merged worktree whose ignored output holds an unpublished package")):
        checks.check(why + " keeps its unit", actions[name]["action"] == "keep"
                     and phase0.UNIQUE in actions[name]["reasons"], "release-hash")
    recoverable = [p for p in packages if p["decision"] == "recoverable"]
    checks.check("the recoverable package's thin receipt names its Release and its source tuple",
                 len(recoverable) == 1 and recoverable[0]["release"] == "plugin/demo/v1.0.0"
                 and recoverable[0]["tuple"]["source_commit"] == "1" * 40, "release-hash")
    checks.equal("every other package is kept as the only copy",
                 sorted(Path(p["path"]).name for p in packages if p["decision"] == "keep"),
                 ["yuki-demo-1.0.0-linux.zip", "yuki-demo-1.1.0-macos.zip", "yuki_demo-1.1.0-py3-none-any.whl"],
                 "release-hash")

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
                 not (transfer / "named-receipt").exists() and archived.is_file()
                 and sha(archived.read_bytes()) == sha(receipt), "worktree-kinds")
    kept = [transfer / "unmerged/src.txt", transfer / "dirty/src.txt", transfer / "unique-receipt/.ci-transfer/receipt.json",
            transfer / "run-candidate/yuki-demo-1.1.0-macos.zip", transfer / "merged-wheel/dist/yuki_demo-1.1.0-py3-none-any.whl",
            repo / "artifacts/EXT-900/run/packages/yuki-demo-1.0.0-linux.zip"]
    checks.check("everything the plan kept is where it was", all(path.is_file() for path in kept))

    # New data lands where the plan once pointed, and a new candidate beside it.
    write(transfer / "run-released/.yuki-source.json", b'{"commit": "later"}\n')
    write(transfer / "run-released/notes.txt", b"written after the cleanup\n")
    git(repo, "worktree", "add", "-q", "--detach", str(transfer / "merged"), "main")
    write(transfer / "merged/.ci-transfer/new.json", b'{"new": true}\n')
    write(transfer / "run-late/.yuki-source.json", b'{"commit": "late"}\n')
    write(transfer / "run-late/yuki-demo-1.2.0-macos.zip", b"a later candidate\n")
    second = clean.apply(plan_path, approved, host, apply=True, probe=quiet)
    checks.check("replaying the approved plan applies nothing a second time",
                 not any(a["result"] == "applied" for a in second["actions"]) and second["freed_bytes"] == 0, "replay")
    checks.check("replaying the approved plan leaves the new data in place",
                 (transfer / "run-released/notes.txt").is_file() and (transfer / "merged/.ci-transfer/new.json").is_file()
                 and (transfer / "run-late/yuki-demo-1.2.0-macos.zip").is_file(), "replay")
    _, again, _ = phase0.plan_repo(inventory, repo, release_map, kept=[], probe=quiet)
    late = by_name(again)["run-late"]
    checks.check("a second plan keeps the later candidate as the only copy",
                 late["action"] == "keep" and phase0.UNIQUE in late["reasons"], "replay")
    return {"first": {k: v for k, v in sorted(results.items())},
            "second": sorted({a["result"] for a in second["actions"]})}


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
    registry = json.loads((tools.dir / "docs/taskbook/v4.1/audit/card-registry.json").read_text(encoding="utf-8"))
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
    tags = {r["tag"] for r in release_map["releases"]}
    checks.check("every published release under releases/ has a record", set(phase0.own_releases(root)) <= tags)
    checks.equal("every Release record names its tag, its source and its original package hashes",
                 [r["tag"] for r in release_map["releases"] if r["problems"]], [])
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


def host_plan(checks, tools, phase0, cfg, main, release_map):
    """This host's dry-run plan for the extensions checkout roots.json registers, with every receipt
    the progress document names traced to where its bytes are now."""
    budget, inventory = tools.budget, tools.inventory
    repo = cfg["repos"]["extensions"]
    checks.equal("roots.json's extensions repository is this checkout's main checkout",
                 inventory.norm(repo), inventory.norm(main))
    kept = [*cfg["protected"], *cfg["toolchains"], cfg["archive"]]
    accepted = os.environ.get("YUKI_V4_ACCEPT_GAPS")
    accepted = json.loads(Path(accepted).read_text(encoding="utf-8")) if accepted else None
    units, plan, packages = phase0.plan_repo(inventory, repo, release_map, kept=kept, accepted_gaps=accepted)
    checks.check("the host plan is a dry run", plan["dry_run"] is True and plan["deleted_bytes"] == 0)
    going = [a for a in plan["actions"] if a["action"] not in ("keep", "review")]
    held = {inventory.norm(Path(u["path"])) for u in units if u["classification"] != "reclaimable"}
    held |= {inventory.norm(Path(p)) for p in kept}
    covering = held | {parent for path in held for parent in path.parents}
    targets = {inventory.norm(Path(a["path"]).parent / m) if a.get("members") else inventory.norm(Path(a["path"]))
               for a in going for m in (a.get("members") or [None])}
    checks.check("the host plan reclaims no kept or unreviewed path, nor a directory holding one",
                 not targets & covering)
    unique = {inventory.norm(Path(p["unit"])) for p in packages if p["decision"] == "keep"}
    checks.check("no unit holding a package without a Release hash is planned to go",
                 not unique & {inventory.norm(Path(a["path"])) for a in going})
    trees = {inventory.norm(Path(w["worktree"])) for w in inventory.worktrees(repo)}
    planned = {inventory.norm(Path(a["path"])): a for a in plan["actions"] if a["kind"] == "worktree"}
    checks.equal("every registered worktree has its own action", set(planned), trees)
    checks.check("a dirty, unmerged or untracked worktree is never planned to go",
                 all(a["action"] in ("keep", "review") for a in planned.values()
                     if {"dirty", "unmerged", "untracked"} & set(a["reasons"])))
    archives = [budget.expand(w["archive"], tools.workspace) for w in phase0.prior_rounds(tools.dir)]
    receipts = phase0.receipt_sources(inventory, plan, repo, archives)
    named = {(r["repo"], r["path"]) for a in plan["actions"] for r in a["preserve"] if r["state"] == "missing"}
    checks.equal("every receipt missing from the checkout is traced to git, an archive round or nowhere",
                 {(r["repo"], r["path"]) for r in receipts}, named)
    return units, plan, packages, receipts


def run(root, output):
    checks = Checks()
    work = output / "work"
    try:
        sys.path.insert(0, str(root / "ci/v4"))
        checks.check("ci/v4/core-tools.lock.json exists", (root / "ci/v4/core-tools.lock.json").is_file())
        import core_tools
        import phase0
        lock = core_contract(checks, core_tools, root)
        tools = core_tools.load(work / "core-tools")
        checks.equal("budget, inventory and clean load from the hash-checked copies",
                     {Path(m.__file__).resolve().parent for m in (tools.budget, tools.inventory, tools.clean)},
                     {(tools.dir / "ci/v4").resolve()})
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
        contract_fixture(checks, core_tools, work / "contract")
        emit("fixture-replay.json", cleanup_fixture(checks, tools, phase0, work / "cleanup"))
        reconciliation_fixture(checks, inventory, phase0)
        emit("unique-card-reconciliation.json", real_reconciliation(checks, tools, phase0, root))
        release_map = real_release_map(checks, phase0, root)

        cfg = budget.host(budget.load_roots(), None, tools.workspace)
        before = {"registered": "extensions" in cfg["repos"]}
        packages = []
        if before["registered"]:
            units, plan, packages, receipts = host_plan(checks, tools, phase0, cfg, core_tools.main_checkout(root),
                                                        release_map)
            native = work / "cleanup-plan.native.json"
            native.write_bytes((json.dumps(plan, indent=2, ensure_ascii=False) + "\n").encode())
            emit("cleanup-plan.json", inventory.evidence_plan(plan, places))
            before.update(phase0.inventory_summary(units, plan, packages, receipts),
                          native_plan={"sha256": sha(native.read_bytes()), "where": "work/cleanup-plan.native.json"})
        else:
            before["reason"] = f"roots.json registers no extensions checkout on host {cfg['name']}"
        emit("release-retention-map.json", dict(release_map, local_packages=packages))
        steady = emit("k16-observation.json", phase0.steady(budget, cfg, policy))
        checks.check("steady is signed only at or under H with every root present",
                     steady["steady"] == (steady["total_bytes"] is not None and steady["total_bytes"] <= policy["hard_limit_bytes"]
                                          and not steady["missing_roots"]))
        committed = committed_plan(checks, tools.clean, root)
        receipt = {
            "status": "PASS", "card_status": "STEADY" if steady["steady"] else "NOT_STEADY" if steady["observed"]
            else "NOT_OBSERVED_HERE",
            "card": CARD, "host": cfg["name"], "measured_at": datetime.datetime.now(datetime.timezone.utc)
            .isoformat(timespec="seconds"), "dry_run": True, "deleted_bytes": 0,
            "core_tools": {"commit": lock["commit"], "source": tools.source},
            "diagnosis": phase0.DIAGNOSIS, "prior_rounds": phase0.prior_rounds(tools.dir),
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
