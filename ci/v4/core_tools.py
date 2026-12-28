"""yuki-core's K16 tools, policy and roots at the commit ci/v4/core-tools.lock.json pins.

yuki-core is their only source; this repository keeps no copy. load() reads every locked file as that
commit holds it, never as yuki-core's working tree does, refuses any file whose SHA-256 is not the
lock's, and runs inventory, budget and clean from the bytes it checked, in memory: no module is
imported from a directory. The policy and roots go into a fresh directory load() makes for itself,
where YUKI_V4_POLICY_PATH and YUKI_V4_ROOTS_PATH point.

yuki-core is YUKI_CORE_ROOT when set, else the yuki-core beside this repository's main checkout, so a
linked worktree finds it too. A snapshot without a yuki-core checkout carries the files instead:

    python ci/v4/core_tools.py materialize --out DIR   # beside the checkout, before the snapshot

and the far side names DIR in YUKI_CORE_TOOLS_DIR, whose files are read and checked against the lock
again before any of them runs.
"""

import argparse
import atexit
import hashlib
import json
import linecache
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOCK = Path(__file__).with_name("core-tools.lock.json")
MODULES = ("inventory", "budget", "clean")  # in import order: budget imports inventory, clean both


class Refused(Exception):
    """The locked files cannot be had with the bytes the lock states."""


class Tools:
    """The modules load() ran, the verified bytes of every locked file by its path in yuki-core, and
    the directory holding the policy and roots."""

    def __init__(self, directory, source, lock, files, modules, workspace):
        self.dir, self.source, self.lock, self.files, self.workspace = directory, source, lock, files, workspace
        self.inventory, self.budget, self.clean = (modules[name] for name in MODULES)


# A carried snapshot has no Git history. Bind its complete manifest, including the
# commit and the two evidence dependencies, to the reviewed win Docker source.
REVIEWED_LOCK = "2dbb0c1ad966a59b0f22ca84c889af376066636cda5d6c3f7dce0cf7b7b5cf3f"


def read_lock(path=LOCK):
    lock = json.loads(Path(path).read_text(encoding="utf-8"))
    if lock.get("repo") != "yuki-core" or not re.fullmatch(r"[0-9a-f]{40}", lock.get("commit") or "") or not (
            isinstance(lock.get("files"), dict) and lock["files"]
            and all(re.fullmatch(r"[0-9a-f]{64}", str(digest)) for digest in lock["files"].values())):
        raise Refused(f"{path} is not a yuki-core lock of a full commit and file SHA-256s")
    canonical = json.dumps(lock, sort_keys=True, separators=(",", ":")).encode()
    if hashlib.sha256(canonical).hexdigest() != REVIEWED_LOCK:
        raise Refused("core tools commit or file list differs from the reviewed win Docker lock")
    return lock


def main_checkout(repo=ROOT):
    """repo's main checkout, also when repo is a linked worktree; None where git cannot tell, or is not
    installed, as in a snapshot that carries the core tools instead."""
    try:
        found = subprocess.run(["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                               capture_output=True, text=True)
    except FileNotFoundError:
        return None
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
        # A tree holds the same file bytes as its commit; only a commit is the history the lock pins.
        kind = subprocess.run(["git", "-C", str(core), "cat-file", "-t", lock["commit"]], capture_output=True, text=True)
        if kind.returncode or kind.stdout.strip() != "commit":
            raise Refused(f"yuki-core holds {lock['commit']} as {kind.stdout.strip() or 'nothing'}, not as a commit")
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


def load(repo=ROOT, lock=None):
    """Tools for this process: each locked module run from its verified bytes and registered under its
    own name before the modules that import it, so their imports find it and nothing on sys.path."""
    if any(name in sys.modules for name in MODULES):
        raise Refused("a module named " + " or ".join(MODULES) + " is already loaded from elsewhere")
    lock = lock or read_lock()
    files, source = locked_files(lock, repo)
    needed = [f"ci/v4/{name}.py" for name in MODULES] + ["ci/v4/budget-policy.json", "ci/v4/roots.json"]
    if any(path not in files for path in needed):
        raise Refused("the lock leaves out one of " + ", ".join(needed))
    directory = Path(tempfile.mkdtemp(prefix="yuki-core-tools-")).resolve()
    atexit.register(shutil.rmtree, directory, ignore_errors=True)
    for name in ("budget-policy.json", "roots.json"):
        (directory / name).write_bytes(files["ci/v4/" + name])
    os.environ["YUKI_V4_POLICY_PATH"] = str(directory / "budget-policy.json")
    os.environ["YUKI_V4_ROOTS_PATH"] = str(directory / "roots.json")
    modules = {}
    try:
        for name in MODULES:
            data = files[f"ci/v4/{name}.py"]
            # Never written: the name the module's code, its tracebacks and inspect go by. budget reads
            # its own source while it loads, which linecache serves from the verified bytes.
            filename = str(directory / f"{name}.py")
            text = data.decode("utf-8")
            linecache.cache[filename] = (len(text), None, text.splitlines(True), filename)
            module = types.ModuleType(name)
            module.__file__ = filename
            sys.modules[name] = modules[name] = module
            exec(compile(data, filename, "exec"), module.__dict__)
    except BaseException:
        for name in modules:
            sys.modules.pop(name, None)
        raise
    return Tools(directory, source, lock, files, modules, workspace(repo))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["materialize"])
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps({"source": materialize(args.out), "files": sorted(read_lock()["files"])}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
