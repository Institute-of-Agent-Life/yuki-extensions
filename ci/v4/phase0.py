"""EXT-071 Phase 0 for yuki-extensions: a dry-run cleanup plan of this repository's regenerable output
that keeps every package no Release vouches for, the K16 steady judgement, and the ledger of unique
completed card IDs.

yuki-core owns the inventory, the plan format, the executor and the K16 guard; ci/v4/core_tools.py
loads them at the locked commit and they arrive here as arguments. This module adds what only this
repository knows: which Release records state the original hash of a package, so that a local copy of
it is recoverable, and how its progress document counted completed cards.
"""

import collections
import datetime
import hashlib
import json
import os
import re
from pathlib import Path

# Each Release this repository publishes or consumes, and the tracked record that states the SHA-256
# of its original packages and the source, SDK and Host they were built from.
RELEASES = {
    "plugin/feishu/v0.1.0": "artifacts/EXT-043/feishu-published-0.1.0/github-publication.json",
    "plugin/memory-maintenance/v0.1.0": "compat/memory-maintenance-0.1.0/release.lock.json",
    "plugin/participation/v0.1.0": "compat/participation-0.1.0/release.lock.json",
    "plugin/participation/v0.2.0": "compat/participation-0.2.0/release.lock.json",
    "plugin/telegram/v0.1.0": "artifacts/EXT-043/published-0.1.0/published-receipt.json",
    "plugin/web-fetch/v0.1.0": "compat/web-fetch-0.1.0/release.lock.json",
    "plugin-base-v1.0.0": "compat/stable-1.0/source.lock.json",
    "plugin-base-v1.1.0": "compat/stable-1.1/source.lock.json",
    "plugin-base-v1.2.0": "compat/stable-1.2/source.lock.json",
    "plugin-base-v1.3.0": "compat/stable-1.3/source.lock.json",
    "plugin-base-v1.4.0": "compat/stable-1.4/source.lock.json",
}
PACKAGE = re.compile(r"\.(zip|whl|crate|tgz|tar|tar\.gz|tar\.xz|tar\.zst)$", re.IGNORECASE)
HEX64 = re.compile(r"[0-9a-f]{64}")
UNIQUE = "unique_package_without_release_hash"
RULE = ("A package, an archive outside third-party and build trees, in a unit the plan would reclaim goes only "
        "when a Release record states its exact SHA-256; that Release's tag and its source, SDK and Host tuple "
        "are the package's thin receipt. Any other package is the only copy and keeps its unit.")
# The readiness snapshot that named the seven cards the running count started from.
BASELINE = "artifacts/readiness/after-signed-web-fetch.json"
LEDGER = "docs/taskbook/v4.1/execution-ledger.json"
DIAGNOSIS = {
    "source": "yuki-core docs/taskbook/v4.1/audit/source/diagnostics/disk-bloat-report-2026-12-05.md",
    "reported": "yuki-extensions about 99 GB, of which .ci-transfer about 97 GB",
    "use": "the diagnosis that sized the problem, not a deletion amount; this card measured the host anew "
           "and deleted nothing",
}


# ---------------------------------------------------------------- Releases

def stated_packages(record):
    """({asset name: SHA-256} of every package a Release record states, in whichever shape the record
    uses, and the names stated with two digests or an unreadable one, which are left out)."""
    stated = {}

    def note(name, digest):
        if isinstance(name, str) and isinstance(digest, str):
            stated.setdefault(name, set()).add(digest.lower().removeprefix("sha256:"))
    for key in ("asset_sha256", "sha256"):
        if isinstance(record.get(key), dict):
            for name, digest in record[key].items():
                note(name, digest)
    assets = record.get("assets")
    pairs = assets.items() if isinstance(assets, dict) else \
        [(asset.get("name"), asset) for asset in assets or () if isinstance(asset, dict)]
    for name, asset in pairs:
        if isinstance(asset, dict):
            note(name, asset.get("sha256") or asset.get("digest"))
    packages, conflicts = {}, []
    for name, digests in sorted(stated.items()):
        if not PACKAGE.search(name):
            continue
        digest = next(iter(digests))
        if len(digests) > 1 or not HEX64.fullmatch(digest):
            conflicts.append(name)
        else:
            packages[name] = digest
    return packages, conflicts


def release_map(root, releases=RELEASES):
    """Each Release with its record's digest, the original package hashes it states, its source, SDK and
    Host tuple, and what keeps any of that from being read."""
    rows = []
    for tag, relative in sorted(releases.items()):
        row = {"tag": tag, "record": relative, "record_sha256": None, "packages": {}, "tuple": None, "problems": []}
        rows.append(row)
        try:
            data = (Path(root) / relative).read_bytes()
            record = json.loads(data)
        except (OSError, ValueError) as error:
            row["problems"].append("the record cannot be read: " + type(error).__name__)
            continue
        packages, conflicts = stated_packages(record)
        host = record.get("host") or ({"source_commit": record["host_source"]} if record.get("host_source") else None)
        row.update(record_sha256=hashlib.sha256(data).hexdigest(), packages=packages,
                   tuple={"source_commit": record.get("source_commit"), "sdk": record.get("sdk"), "host": host})
        if record.get("tag", record.get("release_tag")) != tag:
            row["problems"].append("the record names another tag")
        if not re.fullmatch(r"[0-9a-f]{40}", str(record.get("source_commit"))):
            row["problems"].append("the record states no full source commit")
        if not packages:
            row["problems"].append("the record states no original package hash")
        if conflicts:
            row["problems"].append("names stated with two digests or an unreadable one: " + ", ".join(conflicts))
    return {"format": 1, "rule": RULE, "releases": rows}


def own_releases(root):
    """The tags of the Releases this repository published, one per releases/<unit>/<version>."""
    base = Path(root) / "releases"
    return sorted(f"plugin/{unit.name}/v{version.name}" for unit in base.iterdir()
                  if unit.is_dir() and not unit.name.startswith("._")
                  for version in unit.iterdir() if version.is_dir() and not version.name.startswith("._"))


def packages_in(inventory, item):
    """Package files a unit holds, read without following a link, outside the trees a build or a package
    manager writes again. An AppleDouble sidecar named like a package is metadata, not a package. Of a
    checkout only the ignored files count: git keeps its tracked ones, and inventory keeps a checkout
    with untracked files, but git worktree remove takes its ignored files with it."""
    if item["kind"] in ("worktree", "clone"):
        entries = inventory.status_entries(Path(item["path"]), "--ignored=traditional") or []
        tops = [Path(item["path"]) / rel.rstrip("/") for code, rel in entries if code == "!!"]
    elif item.get("members"):
        tops = [Path(item["path"]).parent / member for member in item["members"]]
    else:
        tops = [Path(item["path"])]
    found = []

    def take(path):
        if PACKAGE.search(path.name) and not path.is_symlink() and not inventory.is_appledouble(path):
            found.append(path)
    for top in tops:
        if top.is_symlink():
            continue
        if top.is_file():
            take(top)
            continue
        for folder, names, files in os.walk(top):
            names[:] = [n for n in names if n not in inventory.THIRD_PARTY_DIRS and n != ".git"]
            for name in files:
                take(Path(folder) / name)
    return found


def retain(inventory, units, release_map):
    """Keep every unit the plan would reclaim that holds a package no Release record states the SHA-256
    of, and name such packages in a unit left for review. Returns each package found."""
    known = {digest: (row["tag"], name, row["tuple"]) for row in release_map["releases"]
             for name, digest in row["packages"].items()}
    found = []
    for item in units:
        if item["classification"] == "keep" or item["kind"] in ("source", "git-metadata", "receipt", "protected",
                                                                 "toolchain"):
            continue
        unique = False
        for path in packages_in(inventory, item):
            digest, size = inventory.read_receipt(path)
            row = {"path": str(path), "unit": item["path"], "sha256": digest, "bytes": size}
            if digest in known:
                tag, asset, source = known[digest]
                row.update(decision="recoverable", release=tag, asset=asset, tuple=source)
            else:
                row.update(decision="keep", reason="no Release record states this SHA-256")
                unique = True
            found.append(row)
        if unique:
            item["reasons"].append(UNIQUE)
            if item["classification"] == "reclaimable":
                item["classification"] = "keep"
    return found


def plan_repo(inventory, repo, release_map, kept=(), accepted_gaps=None, probe=None):
    """This repository's dry-run plan: yuki-core's inventory of the checkout, its transfer space, its
    artifacts and its worktrees, every unit that holds a package no Release vouches for kept, and nothing
    inside or around kept, the host's protected, toolchain and archive roots. (units, plan, packages)"""
    units = inventory.scan(inventory.repo_root(repo), probe=probe, accepted_gaps=accepted_gaps)
    packages = retain(inventory, units, release_map)
    inventory.protect(units, {inventory.norm(Path(path)) for path in kept})
    return units, inventory.plan(units), packages


# ---------------------------------------------------------------- receipts and the host

def prior_rounds(core):
    """The approved cleanup rounds CORE-060 recorded on the Mac, from yuki-core's ledger at the locked
    commit: each plan's digest, what it freed, the host before and after, and its archive."""
    ledger = json.loads((Path(core) / LEDGER).read_text(encoding="utf-8"))
    return [{key: witness[key] for key in ("approved_plan_sha256", "freed_bytes", "k16_before", "k16_after", "archive")}
            for witness in ledger["cards"]["CORE-060"]["witnesses"]
            if witness.get("kind") == "approved-cleanup" and witness.get("host") == "mac"]


def receipt_sources(inventory, plan, repo, archives):
    """Where the bytes are now of each receipt the progress document names but the checkout lacks:
    tracked at origin/main, which git restores; in the archive of an approved cleanup round; or nowhere.
    A stated SHA-256 is compared wherever the bytes are found."""
    blobs, folders = {}, set()
    for entry in (inventory.git(repo, "ls-tree", "-r", "-z", "--full-tree", "origin/main") or "").split("\0"):
        if entry:
            info, _, name = entry.partition("\t")
            blobs[name] = info.split()[2]
            folders.update(parent.as_posix() for parent in Path(name).parents)
    rows, seen = [], set()
    for action in plan["actions"]:
        for record in action["preserve"]:
            key = (record["repo"], record["path"])
            if record["state"] != "missing" or key in seen:
                continue
            seen.add(key)
            name, stated = record["path"], record.get("stated_sha256") or []
            row = {"repo": record["repo"], "path": name, "stated_sha256": stated, "found": None}
            if name in blobs:
                row.update(found="origin/main", matches=inventory.blob_sha256(repo, blobs[name]) in stated
                           if stated else None)
            elif name in folders:
                row.update(found="origin/main", directory=True)
            else:
                for archive in archives:
                    copy = Path(archive) / Path(repo).name / name
                    if copy.is_file():
                        row.update(found="archive " + Path(archive).name,
                                   matches=inventory.read_receipt(copy)[0] in stated if stated else None)
                        break
                    if copy.is_dir():
                        row.update(found="archive " + Path(archive).name, directory=True)
                        break
            rows.append(row)
    return rows


def inventory_summary(units, plan, packages, receipts):
    """What the plan measured for this repository and what it would do, without a path of the host but
    those it would act on."""
    going = [a for a in plan["actions"] if a["action"] not in ("keep", "review")]
    blockers, places = {}, {}
    for action in plan["blockers"]:
        for reason in action["reasons"] or ["-"]:
            blockers[reason] = blockers.get(reason, 0) + 1
    for row in receipts:
        where = (row["found"] or "nowhere").split(" ")[0]
        places[where] = places.get(where, 0) + 1
    return {
        "before": {"totals": plan["totals"], "units": len(units),
                   "k16_share_bytes": sum(u["bytes"] for u in units
                                          if u["kind"] not in ("source", "git-metadata", "receipt")),
                   "k16_share": "ignored, untracked and linked-worktree units, the part of this repository "
                                "K16 counts, by inventory's measure"},
        "would_remove": [{"path": a["path"], "kind": a["kind"], "action": a["action"], "bytes": a["bytes"]}
                         for a in going],
        "would_remove_bytes": sum(a["bytes"] for a in going),
        "projected_after_bytes": plan["projected_after_bytes"],
        "kept_unique_packages": [p for p in packages if p["decision"] == "keep"],
        "blockers": {"count": len(plan["blockers"]), "by_reason": dict(sorted(blockers.items()))},
        "missing_receipts": {"count": len(receipts), "by_place": dict(sorted(places.items())),
                             "archived_by_round": dict(sorted(collections.Counter(
                                 r["found"] for r in receipts if (r["found"] or "").startswith("archive ")).items())),
                             "digest_mismatch": [r for r in receipts if r.get("matches") is False],
                             "nowhere": [{"path": r["path"], "stated_sha256": r["stated_sha256"]}
                                         for r in receipts if r["found"] is None]},
        "open_probe": plan["open_probe"],
    }


def steady(budget, cfg, policy):
    """This host's K16 steady judgement: steady only when one complete observation of every root
    roots.json gives the host is at or under H and no root is missing. Otherwise the record names what
    blocks it, and each missing root what to do before a cleanup here can be signed. A host whose
    roots.json entry registers no extensions checkout is not observed: walking its roots would judge
    yuki-core's host, not this card's."""
    if "extensions" not in cfg["repos"]:
        return {"host": cfg["name"], "observed": False, "steady": False, "total_bytes": None, "missing_roots": [],
                "blockers": [f"roots.json registers no extensions checkout on host {cfg['name']}; the Mac's run "
                             "judges this card's K16 steady state"]}
    h = policy["hard_limit_bytes"]
    missing = [{"root": str(repo), "what": f"the registered {name} repository",
                "to_do": f"restore the {name} checkout here, or take it out of roots.json, then rerun"}
               for name, repo in cfg["repos"].items() if not (Path(repo) / ".git").exists()]
    missing += [{"root": top, "what": "a controlled or environment root",
                 "to_do": "make it a real directory reached without links, then rerun"}
                for top in cfg["measured"] if not top.startswith(budget.WSL) and not Path(top).is_dir()]
    record = {"host": cfg["name"], "observed": True, "h_bytes": h, "warning_bytes": policy["warning_bytes"],
              "observed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
              "method": policy["observation"]["method"], "total_bytes": None, "missing_roots": missing,
              "blockers": [], "note": "an observation proves the moment it was taken, not every instant around it"}
    if missing:
        record["blockers"].append(f"{len(missing)} root(s) of this host are missing")
    else:
        try:
            record["total_bytes"] = budget.observe_host(cfg)
        except OSError as error:
            record["blockers"].append(f"the observation failed: {error}")
    total = record["total_bytes"]
    if total is not None and total > h:
        record["blockers"].append(f"over H: {total} > {h}")
    record["over_warning"] = None if total is None else total > policy["warning_bytes"]
    record["steady"] = total is not None and not record["blockers"]
    return record


# ---------------------------------------------------------------- the unique card ledger

def baseline_cards(root):
    """The cards the running count started from, as the readiness snapshot names them."""
    snapshot = json.loads((Path(root) / BASELINE).read_text(encoding="utf-8"))
    return [card for card, row in snapshot["cards"].items() if row["state"] == "previously_accepted"]


def reconcile(inventory, text, baseline, registry):
    """The unique completed card IDs behind the progress document's running "N／68" count, read with
    yuki-core's parser. The count starts from the baseline cards and rises once per increment; a card
    credited again is a duplicate, and a retired card is still a completed ID but no longer an active
    DONE. Every original slot is kept, with its reason where it differs."""
    events = inventory.increments(text, "EXT")
    claims = [int(n) for n in inventory.RUNNING["EXT"].findall(text)]
    claim = max(claims) if claims else None
    status = {row["id"]: row["status"] for row in registry if row["id"].startswith("EXT-")}
    slots = [{"slot": n, "card": card, "source": BASELINE} for n, card in enumerate(baseline, 1)]
    slots += [{"slot": e["to"], "card": e["card"], "source": "docs/implementation-progress.md"} for e in events]
    first = {}
    for slot in slots:
        card = slot["card"]
        slot.update(status=status.get(card), counted=card not in first)
        if not slot["counted"]:
            slot["reason"] = f"a second acceptance of {card}, counted at slot {first[card]}; a card counts once"
        elif slot["status"] == "RETIRED":
            slot["reason"] = "retired in v4.1: still a completed ID, no longer an active DONE"
        elif slot["status"] != "DONE":
            slot["reason"] = f"the card registry gives it status {slot['status']}"
        first.setdefault(card, slot["slot"])
    unique = sorted(first)
    active = [card for card in unique if status.get(card) == "DONE"]
    registered = sorted(row["id"] for row in registry
                        if row["id"].startswith("EXT-") and row.get("historically_completed"))
    problems = [f"an increment {e['from']} to {e['to']} credited to {e['card']}" for e in events
                if not e["card"] or e["to"] - e["from"] != 1]
    if (events[0]["from"] if events else claim) != len(baseline):
        problems.append(f"the baseline names {len(baseline)} cards, the count starts elsewhere")
    if claim != len(slots):
        problems.append(f"the claim {claim} is not the {len(slots)} slots found")
    return {"original_claim": claim, "baseline": {"source": BASELINE, "cards": baseline},
            "increments": events, "slots": slots, "unique_ids": unique, "unique_count": len(unique),
            "active_done": active, "active_done_count": len(active),
            "retired": [card for card in unique if status.get(card) == "RETIRED"],
            "duplicates": sorted({slot["card"] for slot in slots if not slot["counted"]}),
            "registry": {"source": "yuki-core docs/taskbook/v4.1/audit/card-registry.json", "unique": registered},
            "registry_agrees": unique == registered, "problems": problems}
