"""EXT-071 Phase 0: plan the cleanup of this repository's regenerable output as a dry run that keeps
every package no Release vouches for and every file nothing recognizes, and count the completed cards
by unique ID.

The K00 fixtures run first on every platform: yuki-core's tools run from the locked bytes; the four
kinds of worktree; Releases whose records cannot vouch for a package, in every shape the records take;
an approved cleanup replayed over new data; names shown as other text than their bytes; a card accepted
twice; this host's part inside the build slot, while another card holds it, when the slot is lost
part way, without a readable checkout, and on a host that registers none; and the real entry over
fixed Release records with gaps it has not seen. Then the real sources: the unique-card reconciliation, the
Release retention map, this host's dry-run plan and K16 steady judgement taken inside the host's build
slot, and the committed plan. Nothing outside the fixtures is deleted."""

import contextlib
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from unittest import mock

CARD = "EXT-071"
# yuki-core main where PR #158 merged CORE-059 and CORE-060: the lock may pin it or any commit after it.
CORE_059_060 = "be3a47e11e6ee85f18cfa141be0c2f233e32955a"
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
        tree = subprocess.run(["git", "-C", str(core), "rev-parse", commit + "^{tree}"], capture_output=True, text=True,
                              check=True).stdout.strip()
        _, error = attempt(lambda: core_tools.locked_files(dict(lock, commit=tree), linked))
        checks.check("a lock naming the commit's tree, not a commit, is refused though the tree holds every locked byte",
                     isinstance(error, core_tools.Refused), detail=error)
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


def packages(stem):
    """{file name: SHA-256} of a fixture Release's two platform packages; each package's bytes are its name
    without .zip."""
    return {f"{stem}-{platform}.zip": sha(f"{stem}-{platform}".encode()) for platform in ("linux", "macos")}


def release_shapes():
    """({tag: record}, {tag: the packages it states}): a published Release record in each shape this
    repository's records take, named by the record it copies. An asset list (feishu); per-platform
    archives beside a name-to-digest map (memory-maintenance); an asset map whose platform entries name
    their package only by its URL (participation 0.1.0); platform entries with names and URLs
    (participation 0.2.0); GitHub digests beside a digest map, and no Host (telegram); and a
    plugin-base Release, its own Host."""
    source, host = "3" * 40, {"tag": "plugin-base-v9.0.0", "source_commit": "4" * 40, "archive_sha256": sha(b"host")}

    def url(tag, name):
        return f"https://example.invalid/releases/download/{tag}/{name}"

    def platforms(found, **fields):
        return {platform: {**{key: field(name) for key, field in fields.items()}, "sha256": digest}
                for platform, (name, digest) in zip(("linux", "macos"), found.items())}

    shapes, stated = {}, {}
    tag = "plugin/list/v0.1.0"
    stated[tag] = found = packages("yuki-list-0.1.0")
    shapes[tag] = {"sdk": {"python": "1.1.0", "rust": "1.1.0"}, "host_source": host["source_commit"],
                   "assets": [{"name": n, "sha256": d, "bytes": 1} for n, d in found.items()]}
    tag = "plugin/archives/v0.1.0"
    stated[tag] = found = packages("yuki-archives-0.1.0")
    shapes[tag] = {"sdk": {"version": "1.2.0", "sha256": sha(b"sdk")}, "host": host, "asset_sha256": found,
                   "platforms": platforms(found, archive=lambda name: name)}
    tag = "plugin/urls/v0.1.0"
    stated[tag] = found = packages("yuki-urls-0.1.0")
    shapes[tag] = {"sdk": {"sha256": sha(b"sdk"), "version": "1.3.0"}, "host": dict(host, published=True),
                   "assets": {n: {"sha256": d, "size": 1, "url": url(tag, n)} for n, d in found.items()},
                   "platforms": platforms(found, url=lambda name, tag=tag: url(tag, name))}
    tag = "plugin/named/v0.2.0"
    stated[tag] = found = packages("yuki-named-0.2.0")
    shapes[tag] = {"published": True, "sdk": {"version": "1.4.0"}, "host": host, "asset_sha256": found,
                   "platforms": platforms(found, name=lambda name: name, url=lambda name, tag=tag: url(tag, name))}
    tag = "plugin/digests/v0.1.0"
    stated[tag] = found = packages("digests-0.1.0")
    shapes[tag] = {"sdk": "1.0.0", "sha256": found,
                   "assets": [{"name": n, "digest": "sha256:" + d, "browser_download_url": url(tag, n)}
                              for n, d in found.items()]}
    tag = "plugin-base-v9.0.0"
    stated[tag] = found = packages("yuki-plugin-base-9.0.0")
    shapes[tag] = {"published": True, "sdk": {"python": "9.0.0", "rust": "9.0.0"},
                   "assets": {n: {"digest": "sha256:" + d, "size": 1} for n, d in found.items()},
                   "platforms": platforms(found, archive=lambda name: name)}
    for tag, record in shapes.items():
        record.update(tag=tag, source_commit=host["source_commit"] if tag.startswith("plugin-base-") else source)
        record.setdefault("status", "published-and-downloaded")
    return shapes, stated


# Fields a known record format uses for one asset, each a path of keys into the record. Where a record
# states both, they must agree. phase0.SAME_ASSET must list exactly these.
SAME_ASSET = {
    (("rust_crate_sha256",), ("assets", "rust-sdk", "sha256")),
    (("signer_sha256",), ("assets", "signer.pub", "digest")),
    (("signer", "pubkey_sha256"), ("asset_sha256", "signer.pub")),
    (("release_receipt_sha256",), ("asset_sha256", "release-receipt.json")),
    (("release_preparation_sha256",), ("asset_sha256", "release-preparation.json")),
    (("release_preparation_sha256",), ("assets", "release-preparation.json", "sha256")),
    (("sdk", "sha256"), ("host", "rust_sdk_sha256")),
}


def put(record, path, value):
    """record with value at path, a path of keys, the maps on the way made where missing."""
    for key in path[:-1]:
        record = record.setdefault(key, {})
    record[path[-1]] = value


def release_fixture(checks, tools, phase0, base):
    """In the shapes this repository's Release records take, only the record without a Host has a gap.
    A record still vouches for nothing when the digests it states for one asset, by name or by URL,
    disagree, when it states a digest it ties to no asset, when two fields its format uses for one asset
    disagree, when one entry names two files, when a URL cannot be parsed, when a part of its SDK or Host
    is empty or not of the type its format uses, or when it is not a JSON object; a local copy of such a
    package keeps its unit, and every other record still has its row."""
    inventory = tools.inventory
    shapes, stated = release_shapes()

    def mapped(records, where):
        releases = {}
        for tag, record in records.items():
            releases[tag] = f"{where}/{tag.replace('/', '-')}.json"
            write(base / releases[tag], json.dumps(record, indent=1).encode())
        return phase0.release_map(base, releases)

    found = {row["tag"]: row for row in mapped(shapes, "shapes")["releases"]}
    checks.equal("in every shape this repository's Release records take, the only gap is the record without a Host",
                 {tag: row["problems"] for tag, row in found.items() if row["problems"]},
                 {"plugin/digests/v0.1.0": ["the record states no Host"]}, "release-hash")
    checks.equal("each record without a gap vouches for exactly the packages it states, those named only by URL included",
                 {tag: row["packages"] for tag, row in found.items() if not row["problems"]},
                 {tag: stated[tag] for tag in found if tag != "plugin/digests/v0.1.0"}, "release-hash")
    tag = "plugin/urls/v0.1.0"
    linux = next(name for name in stated[tag] if "linux" in name)

    def changed(edit, shape=tag):
        record = json.loads(json.dumps(shapes[shape]))
        edit(record)
        return record

    unlisted = f"https://example.invalid/releases/download/{tag}/unlisted.zip"
    variants = {
        "its platform entry, named only by URL, states other bytes than its asset entry":
            changed(lambda r: r["platforms"]["linux"].update(sha256=sha(b"other bytes"))),
        "one entry names two files, by its name and by its URL":
            changed(lambda r: r["assets"][linux].update(url=f"https://example.invalid/{tag}/another.zip")),
        "the SDK's version is stated null": changed(lambda r: r["sdk"].update(version=None)),
        "the SDK's version is stated empty": changed(lambda r: r["sdk"].update(version="")),
        "the Host's source commit is stated null": changed(lambda r: r["host"].update(source_commit=None)),
        # a digest the record ties to no asset
        "its platform entry states other bytes and its URL is null":
            changed(lambda r: r["platforms"]["linux"].update(url=None, sha256=sha(b"other bytes"))),
        "its platform entry states a digest and has no URL": changed(lambda r: r["platforms"]["linux"].pop("url")),
        "its platform entry states a digest under a URL that names no asset of the record":
            changed(lambda r: r["platforms"]["linux"].update(url=unlisted)),
        "an entry of its asset list states a digest and names no file":
            changed(lambda r: r["assets"].append({"sha256": sha(b"nameless")}), "plugin/list/v0.1.0"),
        # an SDK or Host identity of another type than its format uses
        "the SDK's version is stated false": changed(lambda r: r["sdk"].update(version=False)),
        "the SDK's version is stated as a number": changed(lambda r: r["sdk"].update(version=1.3)),
        "the SDK's digest is not 64 hex characters": changed(lambda r: r["sdk"].update(sha256="abc")),
        "the SDK is stated as true": changed(lambda r: r.update(sdk=True)),
        "the SDK names no version": changed(lambda r: r["sdk"].pop("version")),
        "the Host's tag is stated false": changed(lambda r: r["host"].update(tag=False)),
        "the Host's archive digest is not 64 hex characters": changed(lambda r: r["host"].update(archive_sha256="0" * 63)),
        "the Host's source commit is stated as a number": changed(lambda r: r["host"].update(source_commit=4444)),
        # a URL that cannot be parsed
        "its platform entry's URL cannot be parsed": changed(lambda r: r["platforms"]["linux"].update(url="https://[broken/a.zip")),
    }
    for number, (why, record) in enumerate(variants.items()):
        row, error = attempt(lambda: mapped({record["tag"]: record}, f"variant-{number}")["releases"][0])
        checks.check(f"a Release vouches for nothing when {why}",
                     error is None and row["decision"] == "keep" and bool(row["problems"]), "release-hash",
                     error or row["problems"])

    listed = {(one, other): label for label, one, other in getattr(phase0, "SAME_ASSET", ())}
    checks.equal("phase0 lists in one table every pair of fields a known record format uses for one asset",
                 set(listed), SAME_ASSET, "release-hash")
    for number, (one, other) in enumerate(sorted(SAME_ASSET)):
        pair = f"{'.'.join(one)} and {'.'.join(other)}"
        rows = []
        for digests in ((sha(b"one asset"), sha(b"one asset")), (sha(b"one asset"), sha(b"another asset"))):
            record = changed(lambda r: (put(r, one, digests[0]), put(r, other, digests[1])), "plugin/archives/v0.1.0")
            row, error = attempt(lambda: mapped({"plugin/archives/v0.1.0": record}, f"pair-{number}-{len(rows)}")["releases"][0])
            rows.append(error or row)
        agreeing, differing = rows
        checks.check(f"a Release whose {pair} agree vouches for its packages; one whose {pair} differ vouches for "
                     "nothing and names the pair",
                     isinstance(agreeing, dict) and agreeing["decision"] == "recoverable"
                     and isinstance(differing, dict) and differing["decision"] == "keep"
                     and any(listed.get((one, other), "\0") in problem for problem in differing["problems"]),
                     "release-hash", rows)

    other = "plugin/list/v0.1.0"
    for why, record in (("its platform entry's URL cannot be parsed", variants["its platform entry's URL cannot be parsed"]),
                        ("it is JSON null", None), ("it is a JSON list", []), ("it is a JSON string", "a record"),
                        ("it is a JSON number", 7)):
        rows, error = attempt(lambda: {row["tag"]: row for row in mapped({tag: record, other: shapes[other]},
                                                                         "one-bad")["releases"]})
        checks.check(f"a record that cannot be judged because {why} is a row kept with its problem, and the next "
                     "record still has its row",
                     error is None and rows[tag]["decision"] == "keep" and bool(rows[tag]["problems"])
                     and rows[other]["decision"] == "recoverable", "release-hash", error or rows)

    crates = changed(lambda r: (put(r, ("assets", "rust-sdk"), {"path": "assets/sdk.crate", "sha256": sha(b"crate")}),
                                r.update(rust_crate_sha256=sha(b"another crate"))), "plugin-base-v9.0.0")
    for number, (why, shape, record, expected) in enumerate((
            ("whose entries agree", tag, shapes[tag], "reclaimable"),
            ("whose platform entry states other bytes", tag, variants[next(iter(variants))], "keep"),
            ("whose platform entry states other bytes and its URL is null", tag,
             variants["its platform entry states other bytes and its URL is null"], "keep"),
            ("whose SDK's version is stated false", tag, variants["the SDK's version is stated false"], "keep"),
            ("whose crate digest and rust-sdk asset differ", "plugin-base-v9.0.0", crates, "keep"))):
        package = next(name for name in stated[shape] if "linux" in name)
        local = base / f"run-{number}" / package
        write(local, package.removesuffix(".zip").encode())
        item = inventory.portable(inventory.unit(local.parent, "ci-run", "reclaimable"))
        _, error = attempt(lambda: phase0.retain(inventory, [item], mapped({shape: record}, f"local-{number}")))
        checks.check(f"a local copy of a package under a record {why} leaves its unit {expected}",
                     error is None and item["classification"] == expected, "release-hash", error or item["classification"])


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


def disguise(item):
    """A copy of a unit or reference as inventory writes one whose name is not UTF-8: the exact bytes in
    path_hex and members_hex, the text beside them showing something else. APFS and NTFS refuse such
    names, so a real name is shown as other text instead."""
    item = json.loads(json.dumps(item))
    if "path_hex" not in item:
        item.update(path_hex=os.fsencode(item["path"]).hex(), path=item["path"] + "\\xff")
    if item.get("members") and "members_hex" not in item:
        item.update(members_hex=[os.fsencode(m).hex() for m in item["members"]],
                    members=[m + "\\xff" for m in item["members"]])
    return item


def plan_keys_fixture(checks, tools, phase0, repo, release_map, base):
    """The real entry's checks on a plan whose every name shows as other text than its bytes: they match
    worktrees, kept units, the targets of removals and the units of kept packages by the bytes, so
    a plan passes or fails them whatever its names show."""
    inventory = tools.inventory
    archive = base / "vault/archive"
    cfg = {"name": "fixture", "repos": {"extensions": repo}, "protected": [], "toolchains": [], "archive": archive}
    units, _, found = phase0.plan_repo(inventory, repo, release_map, kept=kept_roots(cfg), probe=quiet)

    def checked(units, found):
        """What the host plan's checks raise over these units and packages, every name disguised, or None."""
        def run():
            shown = [disguise(u) for u in units]
            return host_plan(Checks(), tools, phase0, cfg, repo, shown, inventory.plan(shown),
                             [dict(p, unit=disguise(p["unit"])) for p in found])
        return attempt(run)[1]

    error = checked(units, found)
    checks.check("a plan whose names show as other text than their bytes passes the host plan's checks", error is None,
                 detail=error)
    run = base / "raw-run"
    write(run / "held/kept.txt", b"kept\n")
    going = inventory.portable(inventory.unit(run, "ci-run", "reclaimable"))
    held = inventory.portable(inventory.unit(run / "held", "ci-run", "keep", ["fixture"]))
    error = checked(units + [going, held], found)
    checks.check("a removal holding a kept unit is caught by the bytes of both names",
                 "reclaims no kept or unreviewed path" in str(error), detail=error)
    package = {"path": str(run / "only.zip"), "unit": {"path": going["path"]}, "decision": "keep"}
    error = checked(units + [going], found + [package])
    checks.check("a removal of a unit holding a kept package is caught by the bytes of the unit's name",
                 "no unit holding a package without a Release hash" in str(error), detail=error)
    write(archive / "merged/output.o", b"output\n")
    for why, place in (("the archive root itself", archive), ("inside the archive root", archive / "merged"),
                       ("holding the archive root", archive.parent)):
        error = checked(units + [inventory.portable(inventory.unit(place, "cache", "reclaimable"))], found)
        checks.check(f"a removal of {why} is caught by the bytes of both names",
                     "nothing equal to, inside or holding a protected root" in str(error), detail=error)
    # The unit's bytes lie inside the archive root; its name shows another parent, as when a parent's name
    # is not UTF-8 and inventory writes it escaped.
    inner = inventory.portable(inventory.unit(archive / "merged", "cache", "reclaimable"))
    inner.update(path_hex=os.fsencode(inner["path"]).hex(), path=str(base / "vault-\\xff/archive/merged"))
    with mock.patch.object(inventory, "scan", return_value=[inner]):
        _, plan, _ = phase0.plan_repo(inventory, repo, release_map, kept=kept_roots(cfg), probe=quiet)
    checks.equal("a unit inside a protected root is kept by the bytes of its name, whatever parent the name shows",
                 [action["action"] for action in plan["actions"]], ["keep"])


def host_fixture(checks, tools, phase0, repo, release_map, base):
    """This host's part of the card on fixture hosts: inside the build slot, after a dead holder of it,
    inherited from a holder, while another card holds it, with the slot lost right after joining it,
    during the inventory, while the plan is checked, while a missing root is found or during the
    observation, with a new holder adding a worktree, with the extensions checkout missing or unreadable,
    with another registered repository unreadable, and on a host that registers none. The fixture's own
    lock stands for the host's."""
    budget = tools.budget
    policy = budget.load_policy()
    quick = dict(policy, lease=dict(policy["lease"], wait_seconds=1))
    lock, controlled = base / "lock", base / "controlled"
    controlled.mkdir(parents=True)
    broken = base / "broken-checkout"
    write(broken / ".git", f"gitdir: {base / 'absent'}\n".encode())
    seen, during = [], {}

    def cfg(**repos):
        return {"name": "fixture", "repos": repos, "lock": lock, "controlled_root": controlled, "env_root": controlled,
                "measured": [str(controlled)], "protected": [], "toolchains": [], "archive": base / "archive"}

    def observe(_):
        seen.append(("observe", slot_event(lock)))
        during.pop("observe", lambda: None)()
        return 1

    def probe(paths):
        seen.append(("inventory", slot_event(lock)))
        during.pop("inventory", lambda: None)()
        return quiet(paths)

    def host(config, main=repo):
        """(what host_section returned, or {}; its judgement, or {}; the exception it raised, or None)"""
        seen.clear()
        result, error = attempt(lambda: host_section(checks, tools, phase0, config, quick, main, release_map,
                                                     observe=observe, probe=probe))
        return result or {}, (result or {}).get("steady") or {}, error

    inherited = os.environ.pop("YUKI_V4_LEASE", None)  # this run's own slot is not the fixture's
    try:
        _, steady, error = host(cfg(core=repo))
        checks.check("a host that registers no extensions checkout takes no slot and is not observed",
                     error is None and steady.get("observed") is False and steady.get("total_bytes", 0) is None
                     and steady.get("card_status") == "NOT_OBSERVED_HERE" and seen == [] and slot_event(lock) is None,
                     detail=error)
        _, steady, error = host(cfg(extensions=repo))
        checks.check("the inventory and the observation run while this card holds the host's build slot",
                     error is None and steady.get("card_status") == "STEADY" and [k for k, _ in seen] == ["inventory", "observe"]
                     and {event for _, event in seen} == {(phase0.OWNER, "acquired")}
                     and slot_event(lock) == (phase0.OWNER, "released"), detail=error or seen)
        # A holder of this machine and platform that died holding the slot, leaving a temporary behind.
        dead = subprocess.Popen([sys.executable, "-c", ""])
        dead.wait()
        ghost = budget.Lease(lock, "core:dead", policy, cfg(extensions=repo))
        generation = ghost.current() + 1
        write(lock / f"lease.{generation}", json.dumps(dict(ghost.state(generation), pid=dead.pid, start=None)).encode())
        write(controlled / policy["controlled_env"]["TMPDIR"] / "left.txt", b"a dead holder's temporary\n")
        _, steady, error = host(cfg(extensions=repo))
        recovery = (steady.get("slot") or {}).get("recovery") or []
        checks.check("after a dead holder the slot's record names what yuki-core's lease protocol cleared for it",
                     error is None and [entry.get("generation") for entry in recovery] == [generation],
                     detail=error or steady.get("slot"))
        other = budget.Lease(lock, "desktop:DESK-001", policy)
        other.acquire(timeout=0)
        try:
            _, steady, error = host(cfg(extensions=repo))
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
                _, steady, error = host(cfg(extensions=repo))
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

        def lost(moment, config=None, then=lambda: None):
            """A run joined to a core:suite holder's slot by its token, the holder letting the slot go at
            moment, then() running after: right after the run joined it ("join"), during the inventory or
            the observation, or right after the run found the slot still its own at the check moment names."""
            suite = budget.Lease(lock, "core:suite", policy)
            suite.acquire(timeout=0)
            joins, still_ours = budget.held_by, phase0.still_ours

            def lets_go():
                suite.release()
                then()

            def joined_then_lets_go(*args):
                holder = joins(*args)
                suite.release()
                return holder

            def found_then_lets_go(slot, held, at):
                ours = still_ours(slot, held, at)
                if at == moment and ours:
                    lets_go()
                return ours

            if moment in ("inventory", "observe"):
                during[moment] = lets_go
            patch = (mock.patch.object(budget, "held_by", joined_then_lets_go) if moment == "join" else contextlib.nullcontext()
                     if moment in ("inventory", "observe") else mock.patch.object(phase0, "still_ours", found_then_lets_go))
            os.environ["YUKI_V4_LEASE"] = suite.token
            try:
                with patch:
                    return host(config or cfg(extensions=repo))
            finally:
                os.environ.pop("YUKI_V4_LEASE")
                during.clear()
                suite.release()

        def discarded(result, steady):
            """Whether a run that lost its slot kept no plan and no reading and is not steady."""
            return (result.get("plan") is None and result.get("packages") == [] and steady.get("observed") is False
                    and steady.get("total_bytes", 0) is None and steady.get("card_status") == "NOT_STEADY"
                    and bool(steady.get("blockers")) and bool((steady.get("slot") or {}).get("lost"))
                    and judged(steady, result.get("plan"), policy["hard_limit_bytes"]))

        for moment, why, measured in (("join", "right after the run joined it", []),
                                      ("inventory", "during the inventory", ["inventory"]),
                                      ("observe", "during the observation", ["inventory", "observe"])):
            result, steady, error = lost(moment)
            checks.check(f"a slot lost {why} leaves no plan and no reading, and the card is not steady",
                         error is None and [k for k, _ in seen] == measured and discarded(result, steady),
                         detail=error or (seen, steady))

        late = base / "late-worktree"

        def adds_worktree():
            """What a new holder of the slot may do: register another worktree of the checkout."""
            git(repo, "worktree", "add", "-q", "--detach", str(late), "main")

        for moment, why, found_at in (
                ("inventory", "during the inventory, a new holder then adding a worktree before the plan is checked",
                 "right after the inventory"),
                ("right after the inventory", "while the plan is checked, a new holder adding a worktree",
                 "while the plan was checked")):
            result, steady, error = lost(moment, then=adds_worktree)
            if late.exists():
                git(repo, "worktree", "remove", str(late))
            checks.check(f"a slot lost {why} leaves no plan, no reading and no crash, and the card is not steady",
                         error is None and "observe" not in [k for k, _ in seen] and discarded(result, steady)
                         and steady["slot"]["lost"] == found_at, detail=error or (seen, steady))
        desktop = base / "absent-desktop"
        result, steady, error = lost("between the inventory and the observation", cfg(extensions=repo, desktop=desktop))
        checks.check("a slot lost while a missing root is found leaves no plan and no reading, and the card is not steady",
                     error is None and "observe" not in [k for k, _ in seen] and discarded(result, steady)
                     and steady["slot"]["lost"] == "on leaving the slot"
                     and [m["root"] for m in steady.get("missing_roots", [])] == [str(desktop)],
                     detail=error or (seen, steady))
        for why, place in (("missing", base / "absent-extensions"), ("one git cannot read", broken)):
            _, steady, error = host(cfg(extensions=place))
            checks.check(f"a registered extensions checkout that is {why} is a missing root with a to-do, not a crash",
                         error is None and steady.get("card_status") == "NOT_STEADY" and seen == []
                         and [m["root"] for m in steady.get("missing_roots", []) if m.get("to_do")] == [str(place)],
                         detail=error or steady)
        # git names this checkout and lists its worktree, but cannot read its index, so its status fails.
        unreadable = base / "unreadable-index"
        write(unreadable / "src.txt", b"source\n")
        git(base, "init", "-q", "-b", "main", str(unreadable))
        git(unreadable, "add", ".")
        git(unreadable, "commit", "-q", "-m", "base")
        git(unreadable, "worktree", "add", "-q", "--detach", str(base / "unreadable-index-linked"), "main")
        (unreadable / ".git/index").write_bytes(b"not an index\n")
        result, steady, error = host(cfg(extensions=unreadable), main=unreadable)
        checks.check("a registered checkout whose status git cannot read, though it names it and lists its worktrees, "
                     "is a missing root with a to-do, not a crash",
                     error is None and "observe" not in [k for k, _ in seen] and result.get("plan") is None
                     and steady.get("card_status") == "NOT_STEADY"
                     and [m["root"] for m in steady.get("missing_roots", []) if m.get("to_do")] == [str(unreadable)],
                     detail=error or steady)
        result, steady, error = host(cfg(extensions=repo, core=unreadable))
        checks.check("another registered repository whose status git cannot read is a missing root with a to-do, "
                     "and nothing is observed",
                     error is None and "observe" not in [k for k, _ in seen] and steady.get("card_status") == "NOT_STEADY"
                     and [m["root"] for m in steady.get("missing_roots", []) if m.get("to_do")] == [str(unreadable)],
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


# Fixed Release records, laid out as this repository lays out its own, for the real entry's fixture.
RECORDS = "tests/fixtures/EXT-071/release-records"
# What each fixed record holds, and the words its row's problem must use; None: the record vouches.
FIXED = {
    "plugin/telegram/v0.1.0": ("is complete, its Host stated", None),
    "plugin/participation/v0.1.0": ("states no package", "no original package hash"),
    "plugin/participation/v0.2.0": ("gives a URL that cannot be parsed", "cannot be parsed"),
    "plugin-base-v1.2.0": ("states its crate with two digests", "rust_crate_sha256"),
    "plugin/memory-maintenance/v0.1.0": ("is JSON null", "not a JSON object"),
    "plugin/web-fetch/v0.1.0": ("is not JSON", "cannot be read"),
    "plugin/feishu/v0.1.0": ("is missing", "cannot be read"),
}


def real_map_fixture(checks, phase0, root, base):
    """The card's real entry over the fixed records committed in RECORDS, never this repository's own: it
    writes a row for every Release, a record that is missing, not JSON, not an object or gives a URL that
    cannot be parsed included, and passes, each row's gaps and decision agreeing. The map it writes is
    kept in base."""
    written = {}

    def emit(name, value):
        written[name] = value
        write(base / name, json.dumps(value, indent=2).encode())

    _, error = attempt(lambda: real_release_map(Checks(), phase0, root / RECORDS, emit))
    rows = {row["tag"]: row for row in (written.get("release-retention-map.json") or {}).get("releases") or []}
    checks.check("the real entry writes every Release row and passes over fixed records with gaps it has not seen",
                 error is None and sorted(rows) == sorted(phase0.RELEASES)
                 and all((row["decision"] == "keep") == bool(row["problems"]) for row in rows.values()), detail=error)
    for tag, (holds, words) in FIXED.items():
        row = rows.get(tag) or {}
        checks.check(f"{tag}, whose fixed record {holds}, is " + ("recoverable" if words is None else "a row kept"),
                     row.get("decision") == "recoverable" if words is None else
                     row.get("decision") == "keep" and any(words in problem for problem in row["problems"]), detail=row)


def judged(steady, plan, h):
    """Whether the K16 judgement and the plan follow the build slot's final state: steady exactly when a
    reading taken in a slot this run kept from before its inventory to after its observation is at or
    under H with every root present; a slot lost at any point leaves no plan, no reading and a blocker."""
    slot, total = steady.get("slot") or {}, steady.get("total_bytes")
    if "lost" in slot and not (plan is None and steady.get("observed") is False and total is None
                               and steady.get("card_status") == "NOT_STEADY" and steady.get("blockers")):
        return False
    kept = slot.get("slot") in ("taken", "inherited") and "lost" not in slot
    return steady.get("steady") == (kept and total is not None and total <= h and not steady.get("missing_roots"))


def kept_roots(cfg):
    """The host's protected, toolchain and archive roots: nothing in or around them is planned to go."""
    return [*cfg["protected"], *cfg["toolchains"], cfg["archive"]]


# ---------------------------------------------------------------- real sources

def release_negatives(checks, core_tools, lock, work):
    """A carried lock has to prove the same revision, dependencies and policy as a checkout."""
    path = work / "trial-lock.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    files = lock["files"]
    old = "d22e027cd28b15a144bc935d1c0f1eaf41ca8cc6"
    wrong = {**files, "ci/v4/budget-policy.json": "0" * 64}
    parent_158 = "c440e69af09a09baa2409f5a6f0b261593891d3a"
    trials = {"revision before the #158 merge": dict(lock, commit=parent_158),
              "other revision with matching files": dict(lock, commit=old),
              "incomplete dependency list": dict(lock, files={p: s for p, s in files.items()
                                                               if p != "ci/v4/clean.py"}),
              "changed policy digest": dict(lock, files=wrong)}
    for path_name in ("ci/win_budget.py", "ci/win_docker.py", "docs/taskbook/main/audit/execution-cards.json"):
        trials["missing " + path_name] = dict(lock, files={n: h for n, h in files.items() if n != path_name})
    trials["stale roots"] = dict(lock, files={**files, "ci/v4/roots.json": "0" * 64})
    trials["wrong taskbook"] = dict(lock, files={**files, "docs/taskbook/main/audit/execution-cards.json":
                                                files["docs/taskbook/v4.1/execution-ledger.json"]})
    rejected = {}
    for reason, candidate in trials.items():
        path.write_text(json.dumps(candidate), encoding="utf-8")
        _, error = attempt(lambda: core_tools.read_lock(path))
        checks.check(reason + " is refused before loading tools", isinstance(error, core_tools.Refused))
        rejected[reason] = str(error)
    carried = work / "carried"
    core_tools.materialize(carried, lock)
    policy = carried / "ci/v4/budget-policy.json"
    policy.write_bytes(policy.read_bytes() + b" ")
    with mock.patch.dict(os.environ, YUKI_CORE_TOOLS_DIR=str(carried)):
        _, error = attempt(lambda: core_tools.locked_files(lock))
    checks.check("changed policy bytes are refused even with a valid lock", isinstance(error, core_tools.Refused))
    rejected["changed carried policy"] = str(error)
    return {"rejected": rejected, "commit": lock["commit"]}


def core_contract(checks, core_tools, root):
    lock = core_tools.read_lock()
    if os.environ.get("YUKI_CORE_TOOLS_DIR"):
        # A snapshot carries the locked files but no history. Its ledger, checked against the lock, is yuki-core's
        # own record of what had merged by the locked commit.
        files, _ = core_tools.locked_files(lock, root)
        cards = json.loads(files["docs/taskbook/v4.1/execution-ledger.json"])["cards"]
        checks.check("the carried yuki-core ledger records CORE-059 and CORE-060 merged by PR #158",
                     all(cards.get(card, {}).get("merged") is True and cards[card].get("pr") == 158
                         for card in ("CORE-059", "CORE-060")))
    else:
        core = core_tools.core_root(root)
        ancestry = core and subprocess.run(["git", "-C", str(core), "merge-base", "--is-ancestor", CORE_059_060,
                                            lock["commit"]], capture_output=True, text=True)
        checks.check("the lock pins a yuki-core commit at or after PR #158's merge of CORE-059 and CORE-060",
                     bool(ancestry) and ancestry.returncode == 0,
                     detail=(ancestry.stderr.strip() or f"exit {ancestry.returncode}") if ancestry
                     else "no yuki-core checkout")
    closure = {"ci/v4/budget.py", "ci/v4/inventory.py", "ci/v4/budget-policy.json", "ci/v4/roots.json"}
    closure.update({"ci/v4/clean.py", "docs/taskbook/v4.1/audit/card-registry.json",
                    "docs/taskbook/v4.1/execution-ledger.json"})
    closure.update({"ci/win_budget.py", "ci/win_docker.py", "docs/taskbook/main/audit/execution-cards.json",
                    "docs/taskbook/main/audit/implementation-baseline.json"})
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


def real_release_map(checks, phase0, root, emit):
    """Every Release row, written before it is checked: a gap is a decision to keep, never a failure."""
    release_map = phase0.release_map(root)
    emit("release-retention-map.json", release_map)
    rows = {row["tag"]: row for row in release_map["releases"]}
    checks.check("every published release under releases/ has a row", set(phase0.own_releases(root)) <= set(rows))
    checks.check("a Release vouches for its packages exactly when its record has no gap, and any gap keeps them",
                 all(row["decision"] == ("keep" if row["problems"] else "recoverable") for row in rows.values()))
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


def host_plan(checks, tools, phase0, cfg, main, units, plan, packages):
    """The checks on this host's dry-run plan for the extensions checkout roots.json registers; returns
    every receipt the progress document names, traced to where its bytes are now."""
    budget, inventory = tools.budget, tools.inventory
    name = cfg["name"]
    repo = cfg["repos"]["extensions"]
    checks.equal(f"{name}: roots.json's extensions repository is this checkout's main checkout",
                 inventory.norm(repo), inventory.norm(main))
    kept = kept_roots(cfg)
    checks.check(f"{name}: the host plan is a dry run", plan["dry_run"] is True and plan["deleted_bytes"] == 0)
    going = [a for a in plan["actions"] if a["action"] not in ("keep", "review")]

    def raw(item):
        """The path of a unit, action or reference at the bytes the executor acts on, not as it is shown."""
        return inventory.norm(phase0.exact(item["path"], item.get("path_hex")))

    held = {inventory.norm(p) for u in units if u["classification"] != "reclaimable" for p in phase0.named(u)}
    covering = held | {parent for path in held for parent in path.parents}
    targets = {inventory.norm(p) for a in going for p in phase0.named(a)}
    checks.check(f"{name}: the host plan reclaims no kept or unreviewed path, nor a directory holding one",
                 not targets & covering)
    roots = {form for p in kept for form in (inventory.norm(Path(p)), Path(p).resolve())}
    checks.check(f"{name}: nothing equal to, inside or holding a protected root is planned to go: the host's "
                 "protected, toolchain and archive roots",
                 not any(t == r or r in t.parents or t in r.parents for t in targets for r in roots))
    unique = {raw(p["unit"]) for p in packages if p["decision"] == "keep"}
    checks.check(f"{name}: no unit holding a package without a Release hash is planned to go",
                 not unique & {raw(a) for a in going})
    trees = inventory.worktrees(repo)
    checks.check(f"{name}: git lists the registered worktrees", trees is not None)
    planned = {raw(a): a for a in plan["actions"] if a["kind"] == "worktree"}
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
    return receipts


def host_section(checks, tools, phase0, cfg, policy, main, release_map, observe=None, probe=None, accepted=None):
    """This host's part of the card: the extensions checkout's dry-run plan and the K16 steady judgement,
    both inside the host's build slot, so no other card moves files while they are measured. The slot
    is checked before the inventory, right after it, before the observation and on every way out; a
    slot lost at any point leaves no plan and no reading, and a plan check that failed after the slot
    was lost is the loss's, not the card's. A checkout git cannot read, before the inventory or in it,
    is a missing root. A host whose roots.json registers no extensions checkout takes no slot and is
    not observed here."""
    budget, inventory = tools.budget, tools.inventory
    result = {"before": {"registered": "extensions" in cfg["repos"]}, "plan": None, "packages": []}
    if not result["before"]["registered"]:
        result["before"]["reason"] = f"roots.json registers no extensions checkout on host {cfg['name']}"
        result["steady"] = phase0.unobserved(cfg)
        return result
    repo, problems = cfg["repos"]["extensions"], {}
    with phase0.build_slot(budget, cfg, policy) as (slot, held):
        result["before"]["slot"] = slot
        if phase0.still_ours(slot, held, "before the inventory"):
            problem = phase0.checkout_problem(inventory, repo)
            if not problem:
                units, plan, packages = phase0.plan_repo(inventory, repo, release_map, kept=kept_roots(cfg),
                                                         accepted_gaps=accepted, probe=probe)
                problem = phase0.unread_checkout(inventory, units, repo)
            if problem:
                problems["extensions"] = result["before"]["checkout_problem"] = problem
            elif phase0.still_ours(slot, held, "right after the inventory"):
                planned = Checks()
                receipts, failed = attempt(lambda: host_plan(planned, tools, phase0, cfg, main, units, plan, packages))
                if failed is None or phase0.still_ours(slot, held, "while the plan was checked"):
                    checks.rows += planned.rows
                    if failed:
                        raise failed
                    result.update(plan=plan, packages=packages)
                    result["before"].update(phase0.inventory_summary(units, plan, packages, receipts))
        result["steady"] = phase0.steady(budget, inventory, cfg, policy, slot, held, observe, problems)
    if "lost" in slot:
        result.update(plan=None, packages=[], before={
            "registered": True, "slot": slot,
            "discarded": f"the build slot stopped being this run's {slot['lost']}, so the plan made in it is dropped"})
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
        negatives = release_negatives(checks, core_tools, lock, work / "lock")
        contract_fixture(checks, core_tools, work / "contract")
        tools = core_tools.load()
        checks.check("budget, inventory and clean are the locked modules, bound to one another",
                     tools.budget.inventory is tools.inventory and tools.clean.budget is tools.budget
                     and tools.clean.inventory is tools.inventory
                     and all(sys.modules[name] is getattr(tools, name) for name in ("budget", "inventory", "clean")))
        budget, inventory = tools.budget, tools.inventory
        policy = budget.load_policy()
        checks.equal("the shared policy's hard line is H", policy["hard_limit_bytes"], 3221225472)
        checks.equal("the warning is 2.5 GiB", policy["warning_bytes"], 2684354560)
        for key, name in (("YUKI_V4_POLICY_PATH", "budget-policy.json"), ("YUKI_V4_ROOTS_PATH", "roots.json")):
            active = Path(os.environ[key])
            checks.check(key + " uses the locked bytes", active.parent == tools.dir
                         and active.read_bytes() == tools.files["ci/v4/" + name])
        hosts = budget.load_roots()["hosts"]
        win = hosts["win"]
        checks.equal("win uses the same controlled Linux build slot as the core suite",
                     (win["ssh_alias"], win["platforms"]["linux-x86_64"]["controlled_root"], win["lock"]),
                     ("win", "/tmp/yuki", "/tmp/yuki/lock"))
        arm = hosts["mac"]["platforms"]["linux-aarch64"]["docker"]
        checks.equal("PR #172 has suite, EXT and EXT-073 reservations",
                     [arm["suite_growth"]["bytes"], arm["card_growth"]["EXT"]["bytes"],
                      arm["card_growth"]["EXT-073"]["bytes"]], [2684354560, 1744830464, 1677721600])
        places = [("{home}", Path.home())] + ([("{workspace}", tools.workspace)] if tools.workspace else [])
        private = {form for place in [output, Path.home(), *([tools.workspace] if tools.workspace else [])]
                   for form in (str(place), place.as_posix())}

        def emit(name, value):
            """Evidence as it is published: host paths through placeholders, checked to name none."""
            value = inventory.published(value, places)
            checks.check(name + " names no host path", not any(p in s for s in strings(value) for p in private))
            (output / name).write_bytes((json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode())
            return value

        current = json.loads(tools.files["docs/taskbook/main/audit/execution-cards.json"])
        baseline = json.loads(tools.files["docs/taskbook/main/audit/implementation-baseline.json"])
        checks.equal("the active taskbook includes 60 extension cards",
                     sum(k.startswith("EXT-") for k in current), 60)
        checks.equal("EXT-071 uses the same upstream as the main baseline",
                     current["EXT-071"]["upstream"], baseline["upstream"])
        checks.equal("the measured slot agrees with the main project policy",
                     policy["hard_limit_bytes"], baseline["slot_hard_limit_bytes"])
        emit("tool-lock-negative.json", negatives)
        emit("core-tools.json", {"lock": lock, "source": tools.source, "verified_files": sorted(lock["files"])})
        replay, fixture_repo, fixture_map = cleanup_fixture(checks, tools, phase0, work / "cleanup")
        emit("fixture-replay.json", replay)
        release_fixture(checks, tools, phase0, work / "releases")
        gate_fixture(checks, tools, phase0, fixture_repo, fixture_map, work / "gate")
        plan_keys_fixture(checks, tools, phase0, fixture_repo, fixture_map, work / "keys")
        host_fixture(checks, tools, phase0, fixture_repo, fixture_map, work / "host")
        reconciliation_fixture(checks, inventory, phase0)
        real_map_fixture(checks, phase0, root, work / "real-map")
        reconciled = real_reconciliation(checks, tools, phase0, root)
        emit("unique-card-reconciliation.json", reconciled)
        release_map = real_release_map(checks, phase0, root, emit)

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
        emit("retention-delta.json", {
            "dry_run": True, "deleted_bytes": 0, "measured_before": before.get("before"),
            "projected_after_bytes": before.get("projected_after_bytes"), "measured_after": None,
            "would_remove_bytes": before.get("would_remove_bytes"), "blockers": before.get("blockers"),
            "missing_receipts": before.get("missing_receipts"), "packages": host["packages"],
            "unique_cards": reconciled["unique_ids"], "duplicates": reconciled["duplicates"],
            "sources": ["release-retention-map.json", "unique-card-reconciliation.json"],
            "checkout_problem": before.get("checkout_problem")})
        steady = emit("k16-observation.json", host["steady"])
        checks.check("steady is signed only from a reading in a build slot this run kept throughout, at or under H, "
                     "with every root present; a slot lost at any point leaves no plan and no reading",
                     judged(steady, plan, policy["hard_limit_bytes"]))
        committed = committed_plan(checks, tools.clean, root)
        receipt = {
            "status": "PASS", "card_status": steady["card_status"],
            "card": CARD, "host": cfg["name"], "measured_at": datetime.datetime.now(datetime.timezone.utc)
            .isoformat(timespec="seconds"), "dry_run": True, "deleted_bytes": 0,
            "slot_recovery": {
                "record": (steady.get("slot") or {}).get("recovery"),
                "note": "deleted_bytes is what the cleanup plan removed: nothing. Taking the build slot runs "
                        "yuki-core's lease protocol, which empties a dead earlier holder's temporaries and run "
                        "directory on this side; record lists each such holder and what was cleared or left for "
                        "it, null when this run found none, inherited the slot or never had it."},
            "core_tools": {"commit": lock["commit"], "source": tools.source},
            "diagnosis": phase0.DIAGNOSIS, "prior_rounds": phase0.prior_rounds(json.loads(tools.files[phase0.LEDGER])),
            "extensions": before, "committed_plan": committed, "steady": steady}
        checks.equal("the receipt claims no deletion this card did not make", receipt["deleted_bytes"], 0)
        checks.equal("the receipt reports, beside the plan's deleted_bytes, what taking the build slot cleared",
                     (receipt.get("slot_recovery") or {}).get("record", "absent"), (steady.get("slot") or {}).get("recovery"))
        receipt = inventory.published(receipt, places)
        checks.check("extensions-cleanup-before-after.json names no host path",
                     not any(p in s for s in strings(receipt) for p in private))
        return "extensions-cleanup-before-after.json", receipt
    finally:
        (output / "assertions.json").write_bytes((json.dumps(checks.rows, indent=2, ensure_ascii=False) + "\n").encode())
        delta = {clause: {"requirement": text, "checks": [r for r in checks.rows if r.get("k00") == clause]}
                 for clause, text in K00.items()}
        (output / "v4-delta-assertions.json").write_bytes((json.dumps(delta, indent=2, ensure_ascii=False) + "\n").encode())
