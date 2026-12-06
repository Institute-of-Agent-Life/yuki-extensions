"""EXT-071 Phase 0 for yuki-extensions: a dry-run cleanup plan of this repository's regenerable output
that keeps every package no Release vouches for and every file nothing recognizes, the K16 steady
judgement taken inside the host's build slot, and the ledger of unique completed card IDs.

yuki-core owns the inventory, the plan format, the executor, the build slot and the K16 guard;
ci/v4/core_tools.py runs them at the locked commit and they arrive here as arguments. This module adds
what only this repository knows: which Release records vouch for the original bytes of a package, so
that a local copy of it is recoverable, what else a unit the plan would reclaim may hold, and how its
progress document counted completed cards.
"""

import collections
import contextlib
import datetime
import hashlib
import json
import os
import re
import stat
import urllib.parse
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
RULE = ("A package anywhere in a unit the plan would reclaim goes only when a Release record that shows it "
        "published and no draft states its exact SHA-256, ties every digest it states to an asset, agrees with "
        "itself on every digest it gives for each asset, whether by the asset's name, its URL or another field "
        "its format uses for it, and states the source, SDK and Host it was built from, each identity of the type "
        "its format uses and no value of them empty; that Release and tuple are the package's thin receipt. A "
        "record with any gap, or one that cannot be read as a JSON object, vouches for nothing: every other "
        "package is the only copy and keeps its unit.")
# Kinds inventory recognizes whole as build output, by directory name, cache tag or header. Their files
# are not judged one by one; a package among them still is.
BUILD_KINDS = {"target", "build-output", "cache", "appledouble"}
# Units that are not output a cleanup takes.
NOT_OUTPUT = ("source", "git-metadata", "receipt", "protected", "toolchain")
# What a CI transfer writes at the top of a run it unpacks: the run's own source, not data of its own.
MARKER = ".yuki-source.json"
# The build slot's holder while this card inventories and observes the host.
OWNER = "extensions:EXT-071"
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

# Name-to-digest maps a record states its assets in.
DIGEST_MAPS = ("asset_sha256", "sha256", "digest")
# Fields a known record format uses for one asset beside its asset entry, each a path of keys into the
# record: where a record states both, they must give the same digest.
SAME_ASSET = (
    ("plugin-base: the Rust SDK crate", ("rust_crate_sha256",), ("assets", "rust-sdk", "sha256")),
    ("plugin-base 1.0: the signer's key", ("signer_sha256",), ("assets", "signer.pub", "digest")),
    ("plugin-base 1.2 on: the signer's key", ("signer", "pubkey_sha256"), ("asset_sha256", "signer.pub")),
    ("a lock's release receipt", ("release_receipt_sha256",), ("asset_sha256", "release-receipt.json")),
    ("a lock's release preparation, in a digest map", ("release_preparation_sha256",),
     ("asset_sha256", "release-preparation.json")),
    ("a lock's release preparation, in an asset map", ("release_preparation_sha256",),
     ("assets", "release-preparation.json", "sha256")),
    ("a lock's Rust SDK crate, as its SDK and as its Host's", ("sdk", "sha256"), ("host", "rust_sdk_sha256")),
)


def nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def hexes(width):
    return lambda value: isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{width}}}", value) is not None


# The type each field that identifies an SDK or a Host takes in the record formats that state one: a
# version or tag is non-empty text, a commit 40 hex digits; a field whose key ends in sha256 is a digest,
# 64 hex digits. An SDK is a version, or a map naming at least one.
IDENTITY = {"version": nonblank, "python": nonblank, "rust": nonblank, "tag": nonblank, "source_commit": hexes(40)}
SDK_VERSIONS = ("version", "python", "rust")


ABSENT = object()


def at_path(record, path):
    """The value at path, a path of keys, in record, or ABSENT."""
    for key in path:
        if not isinstance(record, dict) or key not in record:
            return ABSENT
        record = record[key]
    return record


def digest_text(value):
    """A stated digest as compared: lower case, without a sha256: prefix; "" for null or empty."""
    return str(value or "").strip().lower().removeprefix("sha256:")


def asset_names(key, entry):
    """(every name a record gives one asset entry: its key in an asset map, its name or archive, and the
    file its download URL fetches; each URL field that cannot be parsed)."""
    names, broken = [key, entry.get("name"), entry.get("archive")], []
    for field in ("url", "browser_download_url"):
        if isinstance(entry.get(field), str):
            try:
                names.append(urllib.parse.unquote(urllib.parse.urlsplit(entry[field]).path.rpartition("/")[2]))
            except ValueError:
                broken.append(field)
    return {name for name in names if isinstance(name, str) and name}, broken


def stated_digests(record):
    """({asset name: {digest, ...}}, {every name of an entry that names more than one file}, [problem])
    of every asset a Release record states, in each shape records use: a name-to-digest map (asset_sha256,
    sha256, digest), an asset map or list whose entries carry sha256 or digest, and per-platform entries,
    each stating a digest of one of those assets, reached by name, archive or the file its URL fetches. A
    name stated with different bytes anywhere has two digests; one stated null or empty has a digest that
    cannot be read. A problem names every digest tied to no asset, URL that cannot be parsed, entry that
    is not a map, and pair of SAME_ASSET fields that disagree."""
    stated, aliased, untied, broken, unread = {}, set(), [], [], []
    for key in DIGEST_MAPS:
        if isinstance(record.get(key), dict):
            for name, digest in record[key].items():
                stated.setdefault(name, set()).add(digest_text(digest))
        elif key in record:
            untied.append(key)
    listed = set(stated)
    for key in ("assets", "platforms"):  # assets first: a platform entry states one of them
        group = record.get(key)
        if isinstance(group, dict):
            # an asset map is keyed by asset name, a platform map by platform
            entries = [(f"{key}.{label}", label if key == "assets" else None, entry) for label, entry in group.items()]
        elif isinstance(group, list):
            entries = [(f"{key}[{index}]", None, entry) for index, entry in enumerate(group)]
        else:
            entries = []
            if group is not None:
                unread.append(key)
        for where, key_name, entry in entries:
            if not isinstance(entry, dict):
                unread.append(where)
                continue
            names, bad = asset_names(key_name, entry)
            broken += [f"{where}.{field}" for field in bad]
            digests = {digest_text(entry[field]) for field in ("sha256", "digest") if field in entry}
            if len(names) > 1:
                aliased |= names
            if digests and not (names if key == "assets" else names & listed):
                untied.append(where)
            if key == "assets":
                listed |= names
            for name in names if digests else ():
                stated.setdefault(name, set()).update(digests)
    problems = []
    for label, one, other in SAME_ASSET:
        first, second = at_path(record, one), at_path(record, other)
        if first is not ABSENT and second is not ABSENT and digest_text(first) != digest_text(second):
            problems.append(f"{label}: {'.'.join(one)} and {'.'.join(other)} state different digests")
    for found, why in ((sorted(aliased), "an entry names more than one file"), (untied, "a digest is tied to no asset"),
                       (broken, "a URL cannot be parsed"), (unread, "an entry is not a map")):
        if found:
            problems.append(f"{why}: " + ", ".join(found))
    return stated, aliased, problems


def misfit(value, where):
    """Where value, a stated part of a Release's SDK or Host, holds null or an empty value, or a field that
    identifies the SDK or Host holds a value of another type than its format uses."""
    if value is None or isinstance(value, (str, dict, list)) and not (value.strip() if isinstance(value, str) else value):
        return [where]
    if isinstance(value, dict):
        found = []
        for key, item in value.items():
            fits = IDENTITY.get(key) or (hexes(64) if key.endswith("sha256") else None)
            found += misfit(item, f"{where}.{key}") if fits is None else [] if fits(item) else [f"{where}.{key}"]
        return found
    if isinstance(value, list):
        return [found for index, item in enumerate(value) for found in misfit(item, f"{where}[{index}]")]
    return []


def unpublished(record):
    """Why record does not show a published Release that is no draft, or None."""
    if record.get("draft") or record.get("published") is False:
        return "the record marks the Release a draft or unpublished"
    if record.get("published") is True or str(record.get("status") or "").startswith("published"):
        return None
    return "the record does not state that the Release was published"


def host_of(tag, record):
    """The Host a Release was built for, as its record states it. A plugin-base Release is the Host."""
    if tag.startswith("plugin-base-"):
        return {"tag": tag, "source_commit": record.get("source_commit")}
    return record.get("host") or ({"source_commit": record["host_source"]} if record.get("host_source") else None)


def judge(row, tag, record):
    """Fill row in with what record, a Release record that is a JSON object, states: its original package
    hashes, its source, SDK and Host tuple, and every gap in that."""
    stated, aliased, problems = stated_digests(record)
    disagree = sorted(name for name, digests in stated.items()
                      if len(digests) > 1 or not HEX64.fullmatch(next(iter(digests))))
    built = {"source_commit": record.get("source_commit"), "sdk": record.get("sdk"), "host": host_of(tag, record)}
    row.update(tuple=built, packages={name: next(iter(digests)) for name, digests in sorted(stated.items())
                                      if PACKAGE.search(name) and name not in disagree and name not in aliased})
    gaps = row["problems"]
    if record.get("tag", record.get("release_tag")) != tag:
        gaps.append("the record names another tag")
    if why := unpublished(record):
        gaps.append(why)
    if not re.fullmatch(r"[0-9a-f]{40}", str(built["source_commit"])):
        gaps.append("the record states no full source commit")
    sdk, host = built["sdk"], built["host"]
    if not sdk:
        gaps.append("the record states no SDK")
    if not host:
        gaps.append("the record states no Host")
    elif isinstance(host, dict) and "source_commit" not in host:
        gaps.append("the record states no Host source commit")
    wrong = []
    if sdk:
        versioned = isinstance(sdk, str) or isinstance(sdk, dict) and any(key in sdk for key in SDK_VERSIONS)
        wrong += misfit(sdk, "sdk") if versioned else ["sdk"]
    if host:
        wrong += misfit(host, "host") if isinstance(host, dict) else ["host"]
    if wrong:
        gaps.append("the record states SDK or Host values that are empty or not of the type its format uses: "
                    + ", ".join(wrong))
    if not row["packages"]:
        gaps.append("the record states no original package hash")
    gaps += problems
    if disagree:
        gaps.append("digests that disagree or cannot be read: " + ", ".join(disagree))


def release_map(root, releases=RELEASES):
    """Each Release with its record's digest, the original package hashes it states, its source, SDK and
    Host tuple, every gap in that, and its decision: recoverable when there is none, so its packages can
    be fetched again, else keep, so every local copy of them stays. A record that is missing, cannot be
    read, is not a JSON object or cannot be judged is a row kept with its problem; every other record
    still has its row."""
    rows = []
    for tag, relative in sorted(releases.items()):
        row = {"tag": tag, "record": relative, "record_sha256": None, "packages": {}, "tuple": None,
               "problems": [], "decision": "keep"}
        rows.append(row)
        try:
            data = (Path(root) / relative).read_bytes()
            record = json.loads(data)
        except (OSError, ValueError, RecursionError) as error:
            row["problems"].append("the record cannot be read: " + type(error).__name__)
            continue
        row["record_sha256"] = hashlib.sha256(data).hexdigest()
        if not isinstance(record, dict):
            row["problems"].append("the record is not a JSON object")
            continue
        try:
            judge(row, tag, record)
        except Exception as error:  # a record of a shape no check foresaw is still a row, kept
            row["problems"].append("the record cannot be judged: " + type(error).__name__)
        row["decision"] = "keep" if row["problems"] else "recoverable"
    return {"format": 2, "rule": RULE, "releases": rows}


def own_releases(root):
    """The tags of the Releases this repository published, one per releases/<unit>/<version>."""
    base = Path(root) / "releases"
    return sorted(f"plugin/{unit.name}/v{version.name}" for unit in base.iterdir()
                  if unit.is_dir() and not unit.name.startswith("._")
                  for version in unit.iterdir() if version.is_dir() and not version.name.startswith("._"))


def exact(text, hexed):
    """A path as the executor reaches it: from the bytes the plan recorded when its name is not UTF-8."""
    return Path(os.fsdecode(bytes.fromhex(hexed))) if hexed else Path(text)


def named(item):
    """The paths a unit or action names, at the bytes the executor acts on: its own, or each member's."""
    base = exact(item["path"], item.get("path_hex"))
    if item.get("members"):
        names = item.get("members_hex") or [None] * len(item["members"])
        return [base.parent / exact(name, hexed) for name, hexed in zip(item["members"], names)]
    return [base]


def taken(inventory, item):
    """(what removing item takes, at the bytes the executor acts on; why that cannot be listed, or None).
    A checkout takes its ignored files with it and git keeps the rest, so git must list nothing else in
    one the plan would remove: a change, an untracked file, a directory it cannot open ("!?") or any
    other code means the checkout is not the one the plan was made from."""
    if item.get("members") or item["kind"] not in ("worktree", "clone"):
        return named(item), None
    base = exact(item["path"], item.get("path_hex"))
    entries = inventory.status_entries(base, "--ignored=traditional", "--untracked-files=normal")
    if entries is None:
        return [], "git_status_failed"
    if any(code != "!!" for code, _ in entries):
        return [], "git_lists_more_than_ignored_files"
    return [base / rel.rstrip("/") for _, rel in entries], None


def files_under(top, errors):
    """Every entry under top that is not a directory, links not followed and nothing pruned; whatever
    cannot be read is added to errors."""
    try:
        if not stat.S_ISDIR(os.lstat(top).st_mode):
            yield Path(top)
            return
    except OSError as error:
        errors.append(error)
        return
    for folder, _, names in os.walk(top, onerror=errors.append):
        for name in names:
            yield Path(folder) / name


def retain(inventory, units, release_map):
    """Hold back every unit the plan would reclaim unless each file removing it takes, found at the bytes
    the executor acts on with nothing pruned, is a package a Release vouches for, known build output,
    its CI run's marker, or a receipt the cleanup extracts first. A package no Release vouches for keeps
    its unit; a file nothing recognizes, or one that cannot be read or listed, sends it to review.
    Packages in a unit already left for review are named too. Returns each package found, with its
    unit's path as the plan writes it, path_hex included."""
    vouched, gaps = {}, {}
    for row in release_map["releases"]:
        for name, digest in row["packages"].items():
            if row["decision"] == "recoverable":
                vouched.setdefault(digest, (row["tag"], name, row["tuple"]))
            else:
                gaps.setdefault(digest, []).append(f"{row['tag']} vouches for nothing: " + "; ".join(row["problems"]))
    found = []
    for item in units:
        if item["classification"] == "keep" or item["kind"] in NOT_OUTPUT:
            continue
        judged = item["classification"] == "reclaimable" and item["kind"] not in BUILD_KINDS
        files = {inventory.norm(Path(r["source"])) for r in item["preserve"]
                 if r.get("state") in ("verified", "present")}
        dirs = [inventory.norm(Path(r["source"])) for r in item["preserve"] if r.get("state") == "dir"]
        tops, problem = taken(inventory, item)
        reasons, unique = [problem] if problem else [], False
        for top in tops:
            errors, refused = [], []
            for path in files_under(top, errors):
                if not PACKAGE.search(path.name) or path.is_symlink() or inventory.is_appledouble(path):
                    continue
                digest, size = inventory.read_receipt(path)
                unit = {"path": item["path"], **({"path_hex": item["path_hex"]} if item.get("path_hex") else {})}
                row = {"path": str(path), "unit": unit, "sha256": digest, "bytes": size}
                if digest in vouched:
                    tag, asset, built = vouched[digest]
                    row.update(decision="recoverable", release=tag, asset=asset, tuple=built)
                else:
                    unique = True
                    row.update(decision="keep",
                               reason="; ".join(gaps.get(digest, [])) or "no Release record states this SHA-256")
                found.append(inventory.portable(row))
            stray = [f for f in inventory.unrecognized_files(top, refused) if not PACKAGE.search(f.name)
                     and inventory.norm(f) not in files and not any(d in inventory.norm(f).parents for d in dirs)
                     and not (item["kind"] == "ci-run" and f == top / MARKER)] if judged else []
            reasons += [reason for reason, hit in (("unreadable", errors or refused), ("unrecognized_files", stray))
                        if hit and reason not in reasons]
        if unique:
            item["reasons"].append(UNIQUE)
        if item["classification"] == "reclaimable" and (unique or reasons):
            item["classification"] = "keep" if unique else "needs_review"
            item["reasons"] += [reason for reason in reasons if reason not in item["reasons"]]
    return found


def plan_repo(inventory, repo, release_map, kept=(), accepted_gaps=None, probe=None):
    """This repository's dry-run plan: yuki-core's inventory of the checkout, its transfer space, its
    artifacts and its worktrees, held back where retain() finds a package or a file nothing vouches for,
    and nothing inside or around kept, the host's protected, toolchain and archive roots.
    (units, plan, packages)"""
    units = inventory.scan(inventory.repo_root(repo), probe=probe, accepted_gaps=accepted_gaps)
    packages = retain(inventory, units, release_map)
    protect(inventory, units, kept)
    return units, inventory.plan(units), packages


def protect(inventory, units, kept):
    """Keep every unit equal to, inside or holding one of kept, the host's protected, toolchain and
    archive roots, judged at the bytes the executor acts on, each member of a group too. inventory's own
    protect() reads a unit's shown name, which is not those bytes when they are not UTF-8."""
    roots = {form for path in kept for form in (inventory.norm(Path(path)), Path(path).resolve())}
    for item in units:
        if item["kind"] in ("protected", "toolchain"):
            continue
        paths = [inventory.norm(path) for path in named(item)]
        reason = ("inside_protected" if any(root == path or root in path.parents for path in paths for root in roots)
                  else "holds_protected" if any(path in root.parents for path in paths for root in roots) else None)
        if reason:
            item["classification"] = "keep"
            item["reasons"].append(reason)


# ---------------------------------------------------------------- receipts and the host

def prior_rounds(ledger):
    """The approved cleanup rounds CORE-060 recorded on the Mac in yuki-core's ledger at the locked
    commit: each plan's digest, what it freed, the host before and after, and its archive."""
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


@contextlib.contextmanager
def build_slot(budget, cfg, policy):
    """The host's build slot while this card inventories and observes, as (record, held), held() telling
    whether the slot is still this run's. A run started by the slot's holder gets the holder's token in
    YUKI_V4_LEASE, as yuki-core's ci/check.py passes it, and inherits the slot while that token is the live
    generation. Any other run takes the slot, the lock yuki-core's cards take, waiting at most the policy's
    lease wait. A slot that cannot be had is a blocker in the record: nothing is measured without it."""
    token, lease = os.environ.get("YUKI_V4_LEASE"), None
    try:
        if token:
            record = {"slot": "inherited", "holder": budget.held_by(cfg["lock"], token, policy).get("owner")}

            def held():
                with contextlib.suppress(budget.Busy):
                    return bool(budget.held_by(cfg["lock"], token, policy))
                return False
        else:
            lease = budget.Lease(cfg["lock"], OWNER, policy, cfg)
            lease.acquire(timeout=policy["lease"].get("wait_seconds", 3600))
            record, held = {"slot": "taken", "owner": OWNER, "generation": lease.generation,
                            "recovery": lease.recovery}, lease.still_held
    except (budget.Busy, OSError) as error:
        record = {"slot": "unavailable", "blocker": f"the host's build slot could not be had: {error}"}
        held = lambda: False  # noqa: E731
    try:
        yield record, held
    finally:
        if lease is not None and lease.held:
            lease.release()


def still_ours(slot, held, moment):
    """Whether the build slot build_slot() gave is still this run's at moment. The first moment it is
    found lost is recorded as slot["lost"]; a slot this run never had is not lost, only unavailable."""
    if "blocker" in slot or "lost" in slot:
        return False
    if not held():
        slot["lost"] = moment
    return "lost" not in slot


def unread_checkout(inventory, units, repo):
    """Why the inventory could not read repo with git, or None. A checkout whose status, index or worktree
    list git refuses is one git_failed unit, however rev-parse answered."""
    if any(u["kind"] == "git-repo" and "git_failed" in u["reasons"]
           and inventory.norm(exact(u["path"], u.get("path_hex"))) == inventory.norm(Path(repo)) for u in units):
        return "git cannot list its status, index or worktrees"
    return None


def checkout_problem(inventory, repo):
    """Why git cannot read repo as a checkout of its own, or list its worktrees and its status as
    budget.observe_host() lists them, or None."""
    if not (Path(repo) / ".git").exists():
        return "its .git is missing"
    top = inventory.git(repo, "rev-parse", "--show-toplevel")
    try:
        own = bool(top) and os.path.samefile(top.strip(), repo)
    except OSError:
        own = False
    if not own:
        return "git cannot read it as a checkout"
    if inventory.worktrees(repo) is None:
        return "git cannot list its worktrees"
    if inventory.status_entries(repo, "--ignored=traditional", "--untracked-files=normal") is None:
        return "git cannot list its status"
    return None


def unobserved(cfg):
    """The judgement on a host whose roots.json registers no extensions checkout: not observed here.
    Walking its roots would judge yuki-core's host, not this card's; the Mac's run judges this card."""
    return {"host": cfg["name"], "observed": False, "steady": False, "card_status": "NOT_OBSERVED_HERE",
            "total_bytes": None, "missing_roots": [],
            "blockers": [f"roots.json registers no extensions checkout on host {cfg['name']}; the Mac's run "
                         "judges this card's K16 steady state"]}


def steady(budget, inventory, cfg, policy, slot, held, observe=None, problems=None):
    """This host's K16 steady judgement inside the build slot build_slot() gave: steady only when one
    complete observation of every root roots.json gives the host, taken while the slot stayed this
    run's from before the inventory to after the observation, is at or under H and no root is missing.
    Otherwise the record names what blocks it, and each missing root what to do before a cleanup here
    can be signed. The slot is checked once more on every way out, a missing root's included; a slot
    lost at any point leaves no reading: nothing is observed, or what was is dropped. problems: why the
    caller's inventory could not read a registered checkout, by its name in roots.json;
    checkout_problem() finds the rest. observe stands in for budget.observe_host."""
    h = policy["hard_limit_bytes"]
    record = {"host": cfg["name"], "observed": False, "h_bytes": h, "warning_bytes": policy["warning_bytes"],
              "observed_at": None, "method": policy["observation"]["method"], "slot": slot, "total_bytes": None,
              "missing_roots": [], "blockers": [],
              "note": "an observation proves the moment it was taken, not every instant around it"}
    if "blocker" in slot:
        record["blockers"].append(slot["blocker"])
    elif still_ours(slot, held, "between the inventory and the observation"):
        missing = [{"root": str(repo), "what": f"the registered {name} repository: {problem}",
                    "to_do": f"restore the {name} checkout here, or take it out of roots.json, then rerun"}
                   for name, repo in cfg["repos"].items()
                   if (problem := (problems or {}).get(name) or checkout_problem(inventory, repo))]
        missing += [{"root": top, "what": "a controlled or environment root",
                     "to_do": "make it a real directory reached without links, then rerun"}
                    for top in cfg["measured"] if not top.startswith(budget.WSL) and not Path(top).is_dir()]
        record["missing_roots"] = missing
        if missing:
            record["blockers"].append(f"{len(missing)} root(s) of this host are missing")
        else:
            record["observed_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
            try:
                record.update(total_bytes=(observe or budget.observe_host)(cfg), observed=True)
            except OSError as error:
                record["blockers"].append(f"the observation failed: {error}")
        # every way out of the slot confirms it once
        still_ours(slot, held, "after the observation" if record["observed_at"] else "on leaving the slot")
    if "lost" in slot:
        record.update(observed=False, observed_at=None, total_bytes=None)
        record["blockers"].append(f"the build slot stopped being this run's {slot['lost']}: "
                                  "the plan and the reading made in it are discarded")
    total = record["total_bytes"]
    if total is not None and total > h:
        record["blockers"].append(f"over H: {total} > {h}")
    record["over_warning"] = None if total is None else total > policy["warning_bytes"]
    record["steady"] = total is not None and not record["blockers"]
    record["card_status"] = "STEADY" if record["steady"] else "NOT_STEADY"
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
    DONE. Every original slot is kept, with its reason where it differs; an increment no card heading
    names stays a raw slot outside the unique IDs."""
    events = inventory.increments(text, "EXT")
    claims = [int(n) for n in inventory.RUNNING["EXT"].findall(text)]
    claim = max(claims) if claims else None
    status = {row["id"]: row["status"] for row in registry if row["id"].startswith("EXT-")}
    slots = [{"slot": n, "card": card, "source": BASELINE} for n, card in enumerate(baseline, 1)]
    slots += [{"slot": e["to"], "card": e["card"], "source": "docs/implementation-progress.md"} for e in events]
    first = {}
    for slot in slots:
        card = slot["card"]
        slot.update(status=status.get(card), counted=card is not None and card not in first)
        if card is None:
            slot["reason"] = "no card heading names this increment, so it stays a raw slot outside the unique IDs"
            continue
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
    problems = [f"an increment {e['from']} to {e['to']} credited to {e['card'] or 'no card heading'}" for e in events
                if not e["card"] or e["to"] - e["from"] != 1]
    if (events[0]["from"] if events else claim) != len(baseline):
        problems.append(f"the baseline names {len(baseline)} cards, the count starts elsewhere")
    if claim != len(slots):
        problems.append(f"the claim {claim} is not the {len(slots)} slots found")
    return {"original_claim": claim, "baseline": {"source": BASELINE, "cards": baseline},
            "increments": events, "slots": slots, "unique_ids": unique, "unique_count": len(unique),
            "active_done": active, "active_done_count": len(active),
            "retired": [card for card in unique if status.get(card) == "RETIRED"],
            "duplicates": sorted({slot["card"] for slot in slots if slot["card"] and not slot["counted"]}),
            "registry": {"source": "yuki-core docs/taskbook/v4.1/audit/card-registry.json", "unique": registered},
            "registry_agrees": unique == registered, "problems": problems}
