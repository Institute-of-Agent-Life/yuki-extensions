"""yuki-core's K16 tools, policy and roots at the commit ci/v4/core-tools.lock.json pins.

yuki-core is their only source; this repository keeps no copy. load() writes every locked file, as
that commit holds it and never as yuki-core's working tree does, into a fresh directory, refuses any
file whose SHA-256 is not the lock's, points YUKI_V4_POLICY_PATH and YUKI_V4_ROOTS_PATH at the
copies and imports budget, inventory and clean from there.

yuki-core is YUKI_CORE_ROOT when set, else the yuki-core beside this repository's main checkout, so a
linked worktree finds it too. A snapshot without a yuki-core checkout carries the files instead:

    python ci/v4/core_tools.py materialize --out DIR   # beside the checkout, before the snapshot

and the far side names DIR in YUKI_CORE_TOOLS_DIR, where every file is checked against the lock again.
"""

import argparse
import hashlib
import importlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOCK = Path(__file__).with_name("core-tools.lock.json")
MODULES = ("budget", "inventory", "clean")


class Refused(Exception):
    """The locked files cannot be had with the bytes the lock states."""


class Tools:
    def __init__(self, directory, source, lock, modules, workspace):
        self.dir, self.source, self.lock, self.workspace = directory, source, lock, workspace
        self.budget, self.inventory, self.clean = (modules[name] for name in MODULES)


def read_lock(path=LOCK):
    lock = json.loads(Path(path).read_text(encoding="utf-8"))
    if lock.get("repo") != "yuki-core" or not re.fullmatch(r"[0-9a-f]{40}", lock.get("commit") or "") or not (
            isinstance(lock.get("files"), dict) and lock["files"]
            and all(re.fullmatch(r"[0-9a-f]{64}", str(digest)) for digest in lock["files"].values())):
        raise Refused(f"{path} is not a yuki-core lock of a full commit and file SHA-256s")
    return lock


def main_checkout(repo=ROOT):
    """repo's main checkout, also when repo is a linked worktree; None where git cannot tell."""
    found = subprocess.run(["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                           capture_output=True, text=True)
    return Path(found.stdout.strip()).parent if found.returncode == 0 and found.stdout.strip() else None


def workspace(repo=ROOT):
    """The folder holding the three repositories' main checkouts: roots.json's {workspace}."""
    main = main_checkout(repo)
    return main.parent if main else None


def core_root(repo=ROOT):
    named = os.environ.get("YUKI_CORE_ROOT")
    if named:
        return Path(named)
    folder = workspace(repo)
    return folder / "yuki-core" if folder else None


def locked_files(lock, repo=ROOT):
    """({path: bytes} of every locked file, where they came from), each file's SHA-256 checked."""
    carried = os.environ.get("YUKI_CORE_TOOLS_DIR")
    if carried:
        source = "carried copy in YUKI_CORE_TOOLS_DIR"

        def read(path):
            try:
                return (Path(carried) / path).read_bytes()
            except OSError as error:
                raise Refused(f"the carried copy has no {path}: {error.strerror}")
    else:
        core = core_root(repo)
        if core is None or not (core / ".git").exists():
            raise Refused("no yuki-core checkout: set YUKI_CORE_ROOT, or YUKI_CORE_TOOLS_DIR to a carried copy")
        source = f"git cat-file at yuki-core {lock['commit']}"

        def read(path):
            blob = subprocess.run(["git", "-C", str(core), "cat-file", "blob", f"{lock['commit']}:{path}"],
                                  capture_output=True)
            if blob.returncode:
                raise Refused(f"yuki-core has no {path} at {lock['commit']}")
            return blob.stdout
    files = {}
    for path, digest in sorted(lock["files"].items()):
        data = read(path)
        if hashlib.sha256(data).hexdigest() != digest:
            raise Refused(f"{path}: its SHA-256 is not the one {LOCK.name} states")
        files[path] = data
    return files, source


def materialize(destination, lock=None, repo=ROOT):
    """Write the checked files under destination, which must not hold them yet; returns their source."""
    files, source = locked_files(lock or read_lock(), repo)
    for path, data in files.items():
        target = Path(destination) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "xb") as handle:
            handle.write(data)
    return source


def load(destination, repo=ROOT):
    """Tools for this process: the locked modules imported from their checked copies under destination."""
    if any(name in sys.modules for name in MODULES):
        raise Refused("a module named " + " or ".join(MODULES) + " is already loaded from elsewhere")
    lock = read_lock()
    destination = Path(destination).resolve()
    source = materialize(destination, lock, repo)
    os.environ["YUKI_V4_POLICY_PATH"] = str(destination / "ci/v4/budget-policy.json")
    os.environ["YUKI_V4_ROOTS_PATH"] = str(destination / "ci/v4/roots.json")
    sys.dont_write_bytecode = True  # the copies stay the bytes the lock states
    sys.path.insert(0, str(destination / "ci/v4"))
    modules = {name: importlib.import_module(name) for name in MODULES}
    return Tools(destination, source, lock, modules, workspace(repo))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["materialize"])
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps({"source": materialize(args.out), "files": sorted(read_lock()["files"])}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
