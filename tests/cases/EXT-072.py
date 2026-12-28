"""EXT-072 Phase 0: the five retained Rust plugins and tools/yuki-setup build as one Cargo workspace,
with one lock, profiles at its root and one shared target, and no published package changes.

The run builds Rust, so it first verifies the build slot it inherited, through yuki-core's pinned K16
tools, and refuses to start without one. The root lock's crates are checked against immutable baselines
next, before anything starts cargo, fixtures included, and a lock that fails starts none. Cargo then answers
for the workspace, for the host it builds: the root's metadata read from the root lock as committed, each
member's own view of its workspace and target, a ci build into the shared target and each member's own tests
there, and each member staged alone by ci/package.py, still resolving from its own lock. The published
Releases are checked through their records, the inputs their manifests declare and the bytes of those
inputs, pinned as this card found them, and through their packages, downloaded and hashed. Fixtures show
that each check goes red on the fault it guards against; they write only in the run's private temporary
folder. --out is scanned last, after every build.

Every check runs, cargo's only after the lock's provenance holds, and the run fails at the end with each
check that failed, so a red run names every failing condition rather than the first."""

import concurrent.futures
import contextlib
import copy
import errno
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ci/v4"))
from case_kit import Checks, blob, held_slot, write  # noqa: E402

CARD = "EXT-072"
# The six retained units, by path, with their package names.
MEMBERS = {
    "plugins/telegram": "yuki-telegram",
    "plugins/feishu": "yuki-feishu",
    "plugins/web-fetch": "yuki-web-fetch",
    "plugins/participation": "yuki-participation",
    "plugins/memory-maintenance": "yuki-memory-maintenance",
    "tools/yuki-setup": "yuki-setup",
}
SDK = "yuki-plugin-sdk"
# Why each other crate under the root stays out of the workspace, by the folder that holds it.
LEFT = {
    "plugins/": "an unpublished heavy prototype that leaves the production build graph; its sources and "
                "fixtures stay until its card replaces it (codemode's removal is EXT-074's)",
    "examples/": "an SDK example plugin, not one of the six retained units",
    "releases/": "a release profile: a published one's bytes are its Release's, and each builds only from a staged "
                 "copy",
    "tests/peers/": "a test peer each case builds alone, in a copy, against its own SDK contract",
    "vendor/": "a member's signed SDK crate, unpacked byte for byte: a shared library the member names by path, "
               "never a member",
}
# The five plugins pin five SDK pre-releases of one semver range, which cargo resolves once per source: a
# root [patch] cannot hold two of them, crates.io has none, and a path inside a member makes the SDK a
# member. Each signed crate, unpacked under vendor/, is the compat adapter the member names by path; its
# package still takes the SDK by version (ci/units.py, ci/handshake_cargo.py).


def left_reason(crate):
    return next((why for top, why in LEFT.items() if crate.startswith(top)), None)
K00 = {
    "members": "cargo metadata lists only the six retained units and the shared libraries they need",
    "private-target": "a member's private target found anywhere is red",
    "gateway-identity": "the published gateway packages keep their scope and native ID after the move",
    "published-sha": "no published package's SHA-256 changes",
}
# Taskbook v4.1 K16 5.4: the profiles, at the workspace root only.
PROFILES = {
    "dev": {"debug": 0, "incremental": False},
    "test": {"debug": 0, "incremental": False},
    "ci": {"inherits": "dev", "debug": 0, "incremental": False},
    "release": {"strip": "symbols", "debug": 0, "incremental": False, "lto": "thin", "opt-level": "s",
                "codegen-units": 1, "panic": "unwind"},
}
# Each published Release: the record that states its packages' SHA-256, and that record's SHA-256 as
# this card found it at yuki-extensions 80c5a9e. A record under artifacts/ is read from git when a
# sparse checkout leaves it out of the working tree.
RECORDS = {
    "plugin/feishu/v0.1.0": ("artifacts/EXT-043/feishu-published-0.1.0/github-publication.json",
                             "b818a9c506eeea14be38568803cbd3b892b1bd9161815ebd77c09807ed27382e"),
    "plugin/memory-maintenance/v0.1.0": ("compat/memory-maintenance-0.1.0/release.lock.json",
                                         "433334f285b04b1a45a47e1cd369a27b745500142068f719ea35b500bd7056ff"),
    "plugin/participation/v0.1.0": ("compat/participation-0.1.0/release.lock.json",
                                    "38e38f73231305bad45c7c8382aa3fe9260943e2f3ebce05869075e24e3cb217"),
    "plugin/participation/v0.2.0": ("compat/participation-0.2.0/release.lock.json",
                                    "97395c66462cd7002ed19e7251e74221265bf72df4d6c0dc408924bdfa758c8d"),
    "plugin/telegram/v0.1.0": ("artifacts/EXT-043/published-0.1.0/published-receipt.json",
                               "586cd49e691d7682b65cc5fccd9bf829f7768145f1ccbd4f2bf55bd247491f04"),
    "plugin/web-fetch/v0.1.0": ("compat/web-fetch-0.1.0/release.lock.json",
                                "a994efd43af35ba5f5646c1325a9db3259825748c0a9e74abc9309a6996aafb3"),
}
# The SHA-256 of {input path: its SHA-256} over the inputs each Release's flow hashes (catalog/
# verified.json, or the Release's qualification.json), as found at 80c5a9e. Some inputs had already
# moved on from the Release there; the pin holds them where they were, so this card moves none.
INPUTS = {
    "plugin/feishu/v0.1.0": "3924e6f631c4f82b96a244fe0b3d9c4e7daa6054d030e7c3243510ee6ca42a13",
    "plugin/memory-maintenance/v0.1.0": "ecbbed0cb3f8a7efc9c3e10f9749d57acb1b5f7add1a4ba00f5c9be7d27e723b",
    "plugin/participation/v0.1.0": "3f81075ab3b0c2119cd4cfc5cbab6d3bc7299db308dcfa98d23c19fd633b1fc6",
    "plugin/participation/v0.2.0": "bc8dc87fde92d50353980c103d1ccb4ce71cd0988249278ae73c3d765d32a291",
    "plugin/telegram/v0.1.0": "ff3212cd807dfc63859f12cd138f00ef05c6baa8fd3603f017d322a23d7c0436",
    "plugin/web-fetch/v0.1.0": "99a447079aae5e27356f0c230f4e5c5d744137d2d63fb783c94d38cd04d7ec7b",
}
# Where each published package can be downloaded: its Release's tag, then its name.
RELEASES = "https://github.com/Institute-of-Agent-Life/yuki-extensions/releases/download/"
# The SDK base Releases phase0 also knows: built in yuki-core, their records only live here.
BASE_RECORDS = {
    "plugin-base-v1.0.0": ("compat/stable-1.0/source.lock.json",
                           "3e40e71c7e7c66794591a79f7a3651220496b4c3a4101b3abb8a77c3e8688418"),
    "plugin-base-v1.1.0": ("compat/stable-1.1/source.lock.json",
                           "1d41302c201b59e10ec409e3e90d05ef0740116fab379f40a5740424edb479c5"),
    "plugin-base-v1.2.0": ("compat/stable-1.2/source.lock.json",
                           "4f42d195e62a298221af39b2a3ad9324c81323868b643caadf40158728c3ac79"),
    "plugin-base-v1.3.0": ("compat/stable-1.3/source.lock.json",
                           "cbe73185f3138e469a2502f7b25251f641d2a402097dd8b66b3d274c37b50775"),
    "plugin-base-v1.4.0": ("compat/stable-1.4/source.lock.json",
                           "6cee199f6a7db48131d7e679b09ed79af1707585be3de26b24c0f920a30fbe44"),
}
# Each published Release's profile, releases/<unit>/<version>/, as the SHA-256 of {file: its SHA-256}.
PROFILE_DIRS = {
    "plugin/feishu/v0.1.0": "25d242f23a3caaf76cd5728fd46e7d11e53971ed307425fd7fe0d1c55f12673f",
    "plugin/memory-maintenance/v0.1.0": "8072a6cda64da1a014dd5b0c5ea864a3cb84b1a2dae17657ab8fbeec67cc139e",
    "plugin/participation/v0.1.0": "13106f605c4530bcee5fbc7748ae4ca87a3deb951c736e14942c6d6b8828f185",
    "plugin/participation/v0.2.0": "a4b266689e94291ab433d36a9f030d0851877086cb3e4ac523b67a942d86a4e4",
    "plugin/telegram/v0.1.0": "4710d3bba0650e4c97c25f39a667c29d46ba9fcb3c2e82ce99c4438365ed0bc9",
    "plugin/web-fetch/v0.1.0": "b4f3887228113089de0af286c00057a4c3564b275d68ed3cf78aa2d326e3e434",
}
# The published gateway Releases and the identity each package states: the tag's scope, the plugin's
# native ID, the platform it serves, the program the Host launches and the grants it holds.
GATEWAYS = {
    "plugin/telegram/v0.1.0": {"unit": "plugins/telegram", "id": "telegram", "version": "0.1.0",
                               "platform": "telegram", "program": "yuki-telegram",
                               "grants": ["gateway.inbound", "gateway.send"]},
    "plugin/feishu/v0.1.0": {"unit": "plugins/feishu", "id": "feishu", "version": "0.1.0",
                             "platform": "feishu", "program": "yuki-feishu",
                             "grants": ["gateway.inbound", "gateway.media", "gateway.send", "gateway.recall",
                                        "media.open", "forget.owner"]},
}
# The card names three published gateway packages; this repository has published two. Its Releases are
# telegram 0.1.0, feishu 0.1.0, participation 0.1.0 and 0.2.0, memory-maintenance 0.1.0 and web-fetch 0.1.0,
# and only the first two grant gateway.*. The operator ruled on 2026-12-07 that the card means every
# published gateway package: all are checked, and a new one turns the set check red.
CARD_COUNT = {"named": 3, "published": 2,
              "ruling": "the card's third package has no published Release behind it; every published gateway "
                        "package is checked, and a new one turns the set check red"}
# The member tests that hold each gateway's scope (the bot or app a route belongs to) and its native
# message ID, by the name cargo test prints.
GATEWAY_TESTS = {
    "plugin/telegram/v0.1.0": {
        "scope": ["social::tests::recall_keeps_the_original_bot_and_native_message"],
        "native ID": ["social::tests::recall_keeps_the_original_bot_and_native_message",
                      "social::tests::binds_the_original_reply_only_to_the_first_part"]},
    "plugin/feishu/v0.1.0": {
        "scope": ["segments::tests::quote_precedes_topic_and_recipient_type_comes_from_scope"],
        "native ID": ["ingress::tests::thread_routes_preserve_the_original_root_message",
                      "mentions::tests::native_id_and_label_are_escaped_only_in_original_ranges"]},
}
# The immutable locks every registry crate of the workspace must come from, by source, name, version and
# checksum, each with its SHA-256 as this card found it at 80c5a9e: the signed Release locks, the five
# plugins' own locks, contracts.lock, and tools/yuki-setup's lock as it was before this card, never as it
# edits it. That one is read from git at 80c5a9e, or where a snapshot carries no git, from the copy in
# tests/fixtures/EXT-072, which holds the same bytes.
SETUP_BASE = "tools/yuki-setup/Cargo.lock@80c5a9e"
SETUP_COPY = "tests/fixtures/EXT-072/yuki-setup-80c5a9e.Cargo.lock"
BASELINE_LOCKS = {
    "releases/feishu/0.1.0/Cargo.lock": "ab79d69eb71d92f7494289450353828ba1d01daf3fc9fb11391a680aee8168ff",
    "releases/memory-maintenance/0.1.0/Cargo.lock": "974b6b8076ca57efd55a54bc12b17ac9138db30750ece8b0b4f5edd363ceca28",
    "releases/participation/0.1.0/Cargo.lock": "ff69d2120eaedad67700d6d6b336c183fb4d31de65dbb92e0bbd18f57241dd3b",
    "releases/participation/0.2.0/Cargo.lock": "b13c0a22697fa2ba3c4d6b34cbf12e1b90f530553e2190aaa3b0c763c39b49b5",
    "releases/telegram/0.1.0/Cargo.lock": "ce3e844dbdc18ebbafb6c8e3ed55b9f8bd3359e2028335cf489c189bf68b0a00",
    "releases/web-fetch/0.1.0/Cargo.lock": "021fb3daa1e66799df2d070d5db966e61b084c9f2b28e32f9a86c1911d3eeb9c",
    "plugins/telegram/Cargo.lock": "feaa3157b6ba45ff04fef392f32c7295d73152a79c1ace443d7b48f34c829ef4",
    "plugins/feishu/Cargo.lock": "a9e98761db0c5bd5aa940572e5ac83d985c411e78a8d730a998f97076fab301e",
    "plugins/web-fetch/Cargo.lock": "50449b151af0f64775417f4652ae182d449978daaa70c96256fdb79767814f0b",
    "plugins/participation/Cargo.lock": "e3ba16bd1473f73e592ec854e2ca1dcebe966f4fa543217a66bb82cfe3972df1",
    "plugins/memory-maintenance/Cargo.lock": "0b4c63246725f06eba68d0b1a589dd4af9ca3fbf19b84b4e356ffb20367e95cd",
    "contracts.lock": "201aaf9791cb3f051fe9732748984f267c6a3a0baa20426f23c298391ae1241a",
    SETUP_BASE: "710f9170e90e0174c5f6d0811435ce471f09b332842adadb959077ecba7b1f5e",
}
# Each published Release's inputs as its manifest (catalog/verified.json, or the Release's
# qualification.json) declares them, path and SHA-256, as the SHA-256 of that map at 80c5a9e.
DECLARED = {
    "plugin/feishu/v0.1.0": "3924e6f631c4f82b96a244fe0b3d9c4e7daa6054d030e7c3243510ee6ca42a13",
    "plugin/memory-maintenance/v0.1.0": "3c0c8b8e93a51477fc40e1f30860bd93e1f20956b2ac00f08498c4c8b72bf1c9",
    "plugin/participation/v0.1.0": "4f977577f512ae1b3cdc06bc8c36fc7b97e006d5b26e88a03064659ae3479238",
    "plugin/participation/v0.2.0": "bc8dc87fde92d50353980c103d1ccb4ce71cd0988249278ae73c3d765d32a291",
    "plugin/telegram/v0.1.0": "ffaef5665946604ea36168bb38a7a96c7f70982d84077c59b09f3aee40651d41",
    "plugin/web-fetch/v0.1.0": "99a447079aae5e27356f0c230f4e5c5d744137d2d63fb783c94d38cd04d7ec7b",
}
# Set in the runs the fixtures start, so they start no run of their own.
NESTED = "YUKI_EXT072_NESTED"
# What a run must not start before the root lock's provenance holds: cargo, of any kind, and its toolchain.
TOOLCHAIN = ("cargo", "rustc", "rustup")
# The check of --out, by the name a nested run's assertions give it.
OUT_SCAN = ("nothing this run wrote under --out is a crate or a target directory, so the repository scans find "
            "the same whether --out is inside the repository or outside it")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def digest_map(entries):
    return sha(json.dumps(entries, sort_keys=True).encode())


def toml(path):
    return tomllib.loads(Path(path).read_text(encoding="utf-8"))


class Cargo:
    """Cargo from the repository root, in the environment this run was given."""

    def __init__(self, root, transcript):
        self.root, self.transcript, self.triple = root, transcript, None

    def __call__(self, *args, cwd=None, env=None, check=True, timeout=3600):
        cwd = Path(cwd or self.root)
        done = subprocess.run(["cargo", *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
        self.transcript.append({"command": ["cargo", *args], "cwd": cwd.relative_to(self.root).as_posix()
                                if cwd.is_relative_to(self.root) else "(outside the repository)",
                                "exit_code": done.returncode, "stderr_tail": done.stderr[-4000:]})
        if check and done.returncode:
            raise RuntimeError(f"cargo {' '.join(args)} exited {done.returncode}: {done.stderr[-1500:]}")
        return done

    def host(self):
        """The target this run builds: the host the root's rustc names, as ci/package.py takes it."""
        if not self.triple:
            named = subprocess.run(["rustc", "-vV"], cwd=self.root, capture_output=True, text=True, check=True)
            self.triple = re.search(r"^host: (\S+)$", named.stdout, re.M)[1]
        return self.triple

    def fetch(self, cwd=None):
        """The locked crates the host's build needs, from the cargo cache, else from crates.io: only versions the
        lock names."""
        target = ("--target", self.host())
        if self("fetch", "--locked", "--offline", *target, cwd=cwd, check=False).returncode:
            online = {k: v for k, v in os.environ.items() if k != "CARGO_NET_OFFLINE"}
            self("fetch", "--locked", *target, cwd=cwd, env=online)

    def graph(self, cwd=None, check=True):
        """cargo metadata of the locked graph the host's build resolves, read offline from what fetch brought.
        --locked still holds the whole lock, every platform's crates included."""
        return self("metadata", "--format-version", "1", "--locked", "--offline", "--filter-platform", self.host(),
                    cwd=cwd, check=check)


def carried_fixture(checks, root, work, slot):
    """Where no git can run, as in a snapshot without it, the core tools carried beside the checkout still verify
    this run's build slot: core_tools finds no main checkout, as where git cannot tell, loads the carried copy,
    and its budget holds the same lease. The child gets the lock this run's tools found: the Mac names its lock
    under the workspace, which only git finds there, while hjw names its locks outright."""
    import budget
    import core_tools
    carried = work / "core-tools"
    core_tools.materialize(carried)
    lock = budget.host(budget.load_roots(), None, core_tools.workspace(root))["lock"]
    child = ("import json, os, sys\nsys.path.insert(0, sys.argv[1])\nimport core_tools\ntools = core_tools.load()\n"
             "holder = tools.budget.held_by(sys.argv[2], os.environ['YUKI_V4_LEASE'], tools.budget.load_policy())\n"
             "print(json.dumps({'workspace': tools.workspace and str(tools.workspace), "
             "'carried': tools.source.startswith('carried'), 'holder': holder.get('owner')}))\n")
    env = {k: v for k, v in os.environ.items() if k != "YUKI_CORE_ROOT"}
    env.update({"PATH": "", "YUKI_CORE_TOOLS_DIR": str(carried)})
    done = subprocess.run([sys.executable, "-I", "-c", child, str(root / "ci/v4"), str(lock)], env=env,
                          capture_output=True, text=True, timeout=300)
    found = json.loads(done.stdout) if done.returncode == 0 else None
    checks.check("with no git to run, the core tools carried beside the checkout find no main checkout, as where git "
                 "cannot tell, and verify this run's build slot", found == {
                     "workspace": None, "carried": True, "holder": slot["holder"]}, detail=found or done.stderr[-1500:])


# ---------------------------------------------------------------- private targets

def private_targets(root, members):
    """Every directory named target inside a member, at any depth and under ._ folders too: a build that
    wrote into the member instead of the workspace's one target. A folder it cannot read is no answer:
    it raises OSError naming each one."""
    found, unread = [], []
    for member in members:
        for directory, subdirs, _ in os.walk(root / member, onerror=unread.append):
            found += [(Path(directory) / d).relative_to(root).as_posix() for d in subdirs if d == "target"]
    if unread:
        raise OSError("the private-target scan cannot read " + ", ".join(sorted(
            Path(error.filename).relative_to(root).as_posix() for error in unread)))
    return sorted(found)


def private_target_fixture(checks, base):
    tree = base / "private-target"
    planted = ["plugins/telegram/target/CACHEDIR.TAG", "tools/yuki-setup/src/nested/target/.rustc_info.json",
               "plugins/participation/._scratch/target/CACHEDIR.TAG"]
    for path in [*planted, "plugins/feishu/src/targets.rs", "plugins/web-fetch/src/main.rs",
                 "plugins/memory-maintenance/src/sealed/lib.rs"]:
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        (tree / path).write_bytes(b"fixture\n")
    checks.equal("a target planted in a member, at its top, deep in its sources or under a ._ folder, is found; "
                 "a file named like one is not", private_targets(tree, MEMBERS),
                 ["plugins/participation/._scratch/target", "plugins/telegram/target",
                  "tools/yuki-setup/src/nested/target"], "private-target")
    # A folder the scan cannot list, as a permission error reports it on any platform and any user.
    sealed, scandir = tree / "plugins/memory-maintenance/src/sealed", os.scandir

    def refusing(path="."):
        if Path(path) == sealed:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return scandir(path)
    error = None
    with mock.patch("os.scandir", refusing):
        try:
            private_targets(tree, MEMBERS)
        except OSError as raised:
            error = raised
    checks.check("a member's folder the scan cannot read fails the scan, naming the folder", error is not None
                 and "plugins/memory-maintenance/src/sealed" in str(error), "private-target", error)


# ---------------------------------------------------------------- published packages

def release_folder(tag):
    """A Release's profile, releases/<unit>/<version>, by its tag plugin/<unit>/v<version>."""
    return Path("releases", *tag.removeprefix("plugin/").split("/v"))


def release_inputs(root):
    """{tag: {input path: the SHA-256 its release flow recorded}} for each published Release this card pins,
    selected by its tag: its profile's qualification.json, else its catalog/verified.json entry. A candidate
    under releases/ or in catalog/verified.json that no pinned tag names is never read."""
    verified = json.loads((root / "catalog/verified.json").read_bytes())
    qualified = {tag: root / release_folder(tag) / "qualification.json" for tag in RECORDS}
    return {tag: json.loads(path.read_bytes())["inputs"] if path.is_file() else verified[tag]["inputs"]
            for tag, path in sorted(qualified.items())}


def working_tree(root):
    return lambda path: (root / path).read_bytes() if (root / path).is_file() else None


def profile_files(root, tag):
    folder = root / release_folder(tag)
    return [p.relative_to(root).as_posix() for p in sorted(folder.rglob("*"))
            if p.is_file() and not p.name.startswith("._")]


def published_drift(root, inputs, record=None, read=None):
    """{tag: [what no longer has its pinned bytes]} over each published Release: its record, its inputs as
    its manifest declares them (path and SHA-256), the bytes of those inputs and its release profile.
    record reads a record, read any other file."""
    record = record or (lambda path: blob(root, path))
    read = read or working_tree(root)
    drift = {}
    for tag, (path, pinned) in sorted(RECORDS.items()):
        moved = []
        if sha(record(path)) != pinned:
            moved.append("record")
        if digest_map(inputs[tag]) != DECLARED[tag]:
            moved.append("declared inputs")
        if digest_map({p: None if (data := read(p)) is None else sha(data) for p in inputs[tag]}) != INPUTS[tag]:
            moved.append("inputs")
        folder = profile_files(root, tag)
        prefix = len(release_folder(tag).as_posix()) + 1
        if digest_map({p[prefix:]: None if (data := read(p)) is None else sha(data) for p in folder}) != PROFILE_DIRS[tag]:
            moved.append("release profile")
        if moved:
            drift[tag] = moved
    return drift


def download(tag, name):
    """A published package's bytes, from its GitHub Release."""
    # The win container cannot reach GitHub's release CDN. Its SSH client can
    # carry the original packages. archive_drift hashes every byte in either case.
    if os.environ.get("YUKI_V4_HOST") == "win" and (folder := os.environ.get("YUKI_EXT072_RELEASE_DIR")):
        root = Path(folder).resolve(strict=True)
        package = (root / tag / name).resolve(strict=True)
        if not package.is_relative_to(root) or not package.is_file():
            raise ValueError("invalid carried release package")
        return package.read_bytes()
    from download_http import read_get
    return read_get(RELEASES + f"{tag}/{name}", timeout=120)


def archive_drift(stated, fetch, observed):
    """{tag: [each published package whose bytes, as fetch(tag, name) gives them, differ from the SHA-256
    its record states]}. observed gets each package's SHA-256 and size."""
    jobs = [(tag, name) for tag, packages in sorted(stated.items()) for name in sorted(packages)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        bodies = dict(zip(jobs, pool.map(lambda job: fetch(*job), jobs)))
    drift = {}
    for (tag, name), data in bodies.items():
        observed.setdefault(tag, {})[name] = {"sha256": sha(data), "bytes": len(data)}
        if sha(data) != stated[tag][name]:
            drift.setdefault(tag, []).append(name)
    return drift


def record_packages(phase0, tag, data):
    row = {"problems": []}
    phase0.judge(row, tag, json.loads(data))
    return row["packages"]


def published_fixture(checks, root, inputs):
    """The same comparison goes red on one changed byte: in a record, in an input, in a release profile
    (whose files are inputs too)."""
    record_path = RECORDS["plugin/web-fetch/v0.1.0"][0]
    tampered_input = sorted(inputs["plugin/feishu/v0.1.0"])[0]
    tampered_profile = "releases/telegram/0.1.0/Cargo.lock"

    def tamper(read, victim):
        return lambda path: read(path) + b" " if path == victim else read(path)
    record = lambda path: blob(root, path)
    cases = {"record": (tamper(record, record_path), None, {"plugin/web-fetch/v0.1.0": ["record"]}),
             "input": (None, tamper(working_tree(root), tampered_input), {"plugin/feishu/v0.1.0": ["inputs"]}),
             "profile": (None, tamper(working_tree(root), tampered_profile),
                         {"plugin/telegram/v0.1.0": ["inputs", "release profile"]})}
    for what, (records, files, expected) in cases.items():
        found = published_drift(root, inputs, records, files)
        checks.equal(f"a published {what} with one byte changed is found as drift of its Release alone", found, expected,
                     "published-sha")
    declared = copy.deepcopy(inputs)
    declared["plugin/feishu/v0.1.0"]["releases/feishu/0.1.0/Cargo.lock"] = "0" * 64
    checks.equal("a published Release whose manifest declares another SHA-256 for one input is found as drift of "
                 "its Release alone", published_drift(root, declared), {"plugin/feishu/v0.1.0": ["declared inputs"]},
                 "published-sha")
    with checks.judged("a published package that differs from its record", "published-sha"):
        stated = {"plugin/web-fetch/v0.1.0": {"kept.zip": sha(b"kept"), "changed.zip": sha(b"original")}}
        checks.equal("a published package whose bytes differ from the SHA-256 its record states is found, alone",
                     archive_drift(stated, lambda tag, name: b"kept" if name == "kept.zip" else b"changed", {}),
                     {"plugin/web-fetch/v0.1.0": ["changed.zip"]}, "published-sha")


def published_section(checks, root, phase0):
    inputs = release_inputs(root)
    checks.equal("every published Release has its record, inputs and release profile pinned",
                 (sorted(inputs), sorted(phase0.RELEASES), sorted(PROFILE_DIRS)),
                 (sorted(INPUTS), sorted([*RECORDS, *BASE_RECORDS]), sorted(RECORDS)), "published-sha")
    with checks.judged("the SDK base Releases' records", "published-sha"):
        checks.equal("each SDK base Release's record, which states its packages' SHA-256, keeps its bytes",
                     {tag: sha(blob(root, path)) for tag, (path, _) in BASE_RECORDS.items()},
                     {tag: pinned for tag, (_, pinned) in BASE_RECORDS.items()}, "published-sha")
    parity = {}
    for tag, (path, pinned) in sorted(RECORDS.items()):
        with checks.judged(f"{tag}: its record", "published-sha"):
            data = blob(root, path)
            parity[tag] = {"record": path, "record_sha256": sha(data),
                           "record_read_from": "working tree" if (root / path).is_file() else "git HEAD (sparse checkout)",
                           "packages": record_packages(phase0, tag, data),
                           "release_profile": profile_files(root, tag),
                           "inputs": len(inputs[tag]),
                           "inputs_that_had_moved_on_before_this_card": sorted(
                               p for p, h in inputs[tag].items()
                               if not (root / p).is_file() or sha((root / p).read_bytes()) != h)}
            checks.check(f"{tag}: its record states the SHA-256 of each published package", parity[tag]["packages"],
                         "published-sha")
    checks.equal("no published Release's record, release inputs or release profile moved: every published package "
                 "keeps its SHA-256 and the tuple it was built from", published_drift(root, inputs), {}, "published-sha")
    with checks.judged("the published packages, downloaded", "published-sha"):
        observed = {}
        drift = archive_drift({tag: parity[tag]["packages"] for tag in parity}, download, observed)
        for tag, rows in observed.items():
            parity[tag]["downloaded"] = rows
        checks.equal("each published package, downloaded from its Release, has the SHA-256 its record states",
                     drift, {}, "published-sha")
    published_fixture(checks, root, inputs)
    return parity


def gateway_release_section(checks, root):
    """The published gateway packages: each published Release this card pins (the tags its SHA checks pin) whose
    manifest grants a gateway capability, with what it states about itself, beside the card's count. A
    releases/ folder no pinned tag names has no published Release behind it: it is listed as unpublished and
    never counted."""
    found = {}
    for tag in sorted(RECORDS):
        manifest = toml(root / release_folder(tag) / "plugin.toml")
        if any(grant.startswith("gateway.") for grant in manifest.get("grants", [])):
            found[tag] = {"tag_scope": f"plugin/{manifest['id']}/v", "id": manifest["id"],
                          "version": manifest["version"], "platform": manifest.get("platform"),
                          "program": manifest["program"], "grants": manifest["grants"]}
    folders = {f"plugin/{folder.parent.name}/v{folder.name}" for folder in (root / "releases").glob("*/*")
               if folder.is_dir() and not folder.name.startswith("._") and not folder.parent.name.startswith("._")}
    checks.equal("the published Releases that grant a gateway capability are the gateway packages this card checks",
                 sorted(found), sorted(GATEWAYS), "gateway-identity")
    for tag, expected in GATEWAYS.items():
        checks.equal(f"{tag} keeps its published scope and native ID: tag scope, id, platform, program, grants",
                     found.get(tag), {"tag_scope": f"plugin/{expected['id']}/v",
                                      **{k: expected[k] for k in ("id", "version", "platform", "program", "grants")}},
                     "gateway-identity")
    return {"found": sorted(found), "packages": found, "unpublished": sorted(folders - set(RECORDS)),
            "card_count": CARD_COUNT}


def gateway_receipt(checks, gateways):
    """The receipt keeps the card's count, the published count and the operator's ruling. Their values are
    written here, 3, 2 and a ruling, never read from the constant that writes them, so dropping one is red."""
    count = gateways.get("card_count") or {}
    checks.equal("the gateway receipt lists the two published gateway packages, with the card's three and the "
                 "operator's ruling beside them",
                 (len(gateways.get("found", [])), count.get("named"), count.get("published"),
                  bool(str(count.get("ruling") or "").strip())), (2, 3, 2, True), "gateway-identity")


def gateway_set_fixture(checks, root, work):
    """The gateway set comes from the published tags this card pins: a releases/ folder no pinned tag names, as a
    candidate granting gateway.* would be, is listed as unpublished and never counted. The fixture's tree holds
    the pinned Releases' manifests alone and a candidate of its own, at a pre-release version
    ci/publish-plugin.py refuses to tag, so no candidate the repository holds can collide with it or join it."""
    tree, candidate = work / "gateway-set", "plugin/telegram/v0.0.0-ext072-fixture"
    for tag in RECORDS:
        manifest = release_folder(tag) / "plugin.toml"
        (tree / manifest).parent.mkdir(parents=True)
        shutil.copyfile(root / manifest, tree / manifest)
    published = (root / "releases/telegram/0.1.0/plugin.toml").read_text(encoding="utf-8")
    manifest = tree / release_folder(candidate) / "plugin.toml"
    manifest.parent.mkdir()
    manifest.write_text(published.replace('version = "0.1.0"', 'version = "0.0.0-ext072-fixture"', 1), encoding="utf-8")
    sub = Checks()
    found = gateway_release_section(sub, tree)
    checks.equal("a releases/ folder no pinned published tag names is listed as unpublished, never counted as a "
                 "published gateway package", (found["found"], found.get("unpublished"), sub.failures()),
                 (sorted(GATEWAYS), [candidate], []), "gateway-identity")


def candidate_fixture(checks, root, work):
    """A repository may later hold legitimate unpublished candidates: telegram 0.2.0 under releases/ with a
    qualification.json of its own, feishu 0.2.0 there without one but registered in catalog/verified.json, as
    ci/publish-plugin.py needs before it prepares a tag. In such a tree the published-SHA check still reads
    the pinned Releases' inputs alone, the gateway set lists the candidates as unpublished, and the gateway set
    fixture still runs."""
    tree = work / "candidates"
    for tag in RECORDS:
        shutil.copytree(root / release_folder(tag), tree / release_folder(tag), ignore=shutil.ignore_patterns("._*"))
    verified = json.loads((root / "catalog/verified.json").read_bytes())
    verified["plugin/feishu/v0.2.0"] = verified["plugin/feishu/v0.1.0"]
    (tree / "catalog").mkdir()
    (tree / "catalog/verified.json").write_text(json.dumps(verified), encoding="utf-8")
    for unit, qualified in (("telegram", True), ("feishu", False)):
        folder = tree / "releases" / unit / "0.2.0"
        shutil.copytree(tree / "releases" / unit / "0.1.0", folder)
        manifest = folder / "plugin.toml"
        manifest.write_text(manifest.read_text(encoding="utf-8").replace('version = "0.1.0"', 'version = "0.2.0"', 1),
                            encoding="utf-8")
        if qualified:
            (folder / "qualification.json").write_text(json.dumps({"inputs": {f"plugins/{unit}/Cargo.toml": "0" * 64}}),
                                                       encoding="utf-8")
    with checks.judged("the published inputs beside unpublished candidates", "published-sha"):
        checks.equal("with unpublished candidates under releases/ and in catalog/verified.json, the published-SHA check "
                     "reads the inputs of the pinned published Releases alone",
                     {tag: digest_map(inputs) for tag, inputs in release_inputs(tree).items()}, DECLARED, "published-sha")
    sub = Checks()
    with sub.judged("the published gateway set fixture"):
        gateway_set_fixture(sub, tree, work / "candidates-work")
    found = gateway_release_section(sub, tree)
    checks.equal("with unpublished candidates under releases/, the gateway set lists them as unpublished and its checks "
                 "and fixture pass there", (found["found"], found["unpublished"], sub.failures()),
                 (sorted(GATEWAYS), ["plugin/feishu/v0.2.0", "plugin/telegram/v0.2.0"], []), "gateway-identity")


def receipt_fixture(checks, root):
    """The receipt check holds the card's numbers itself: a receipt written without the card's count, the
    published count or the ruling, or with an empty ruling, fails it."""
    variants = {f"without {key}": {k: v for k, v in CARD_COUNT.items() if k != key} for key in CARD_COUNT}
    variants["with an empty ruling"] = dict(CARD_COUNT, ruling="")
    failed = {}
    for label, count in variants.items():
        sub = Checks()
        with mock.patch.dict(globals(), {"CARD_COUNT": count}), sub.judged("the gateway receipt"):
            gateway_receipt(sub, gateway_release_section(Checks(), root))
        failed[label] = sub.failures()
    checks.check("a gateway receipt written without the card's count, the published count or the ruling, or with an "
                 "empty ruling, fails its check", all(failed.values()), "gateway-identity", failed)


# ---------------------------------------------------------------- the workspace

def crate_members(crate):
    """{path inside the package: bytes} of a .crate archive."""
    members = {}
    with tarfile.open(fileobj=io.BytesIO(crate.read_bytes()), mode="r:gz") as archive:
        for member in archive.getmembers():
            if member.isfile():
                members[member.name.split("/", 1)[1]] = archive.extractfile(member).read()
    return members


def tree_files(directory):
    return {p.relative_to(directory).as_posix(): p.read_bytes() for p in sorted(directory.rglob("*"))
            if p.is_file() and not any(part.startswith("._") for part in p.relative_to(directory).parts)}


def signed_sdks(root):
    """{member path: (contract path, SDK version, crate path, crate SHA-256)} from each unit's catalog entry."""
    found = {}
    for member in MEMBERS:
        unit = json.loads((root / "catalog" / (Path(member).name + ".json")).read_bytes())
        contract = unit["source"].get("sdk_contract")
        if contract:
            lock = json.loads((root / contract).read_bytes())
            version = lock["sdk"]["rust"]
            found[member] = (contract, version, (root / contract).parent / f"{SDK}-{version}.crate", lock["rust_crate_sha256"])
    return found


def manifest_section(checks, root):
    """What the root manifest states: membership, exclusions and profiles."""
    manifest = toml(root / "Cargo.toml")
    workspace = manifest.get("workspace") or {}
    checks.check("the repository root is a Cargo workspace and no package", workspace and "package" not in manifest,
                 "members")
    profiles = manifest.get("profile", {})
    checks.equal("the root holds the K16 dev, test, ci and release profiles", {k: profiles.get(k) for k in PROFILES},
                 PROFILES, "members")
    channels = {m or ".": toml(root / m / "rust-toolchain.toml")["toolchain"]["channel"] for m in ["", *MEMBERS]}
    checks.equal("the root pins the Rust its members pin, so cargo run from the root builds them with it",
                 set(channels.values()), {"1.96.0"}, "members")
    holding = sorted(member for member in MEMBERS if "profile" in toml(root / member / "Cargo.toml"))
    checks.equal("no member declares a profile of its own", holding, [], "members")
    excluded = workspace.get("exclude", [])
    crates = sorted(p.parent.relative_to(root).as_posix() for p in root.rglob("Cargo.toml")
                    if p.parent != root and not any(part.startswith(".") or part in ("target", "artifacts")
                                                     for part in p.relative_to(root).parts))
    outside = [c for c in crates if c not in MEMBERS]
    uncovered = [c for c in outside if not any(c == e or c.startswith(e.rstrip("/") + "/") for e in excluded)]
    checks.equal("every other crate under the root is excluded from the workspace", uncovered, [], "members")
    return manifest, outside


def own_views(checks, root, cargo):
    """Each member's own view, with no target directory set: the workspace it belongs to and where it builds."""
    env = {k: v for k, v in os.environ.items() if k not in ("CARGO_TARGET_DIR", "CARGO_BUILD_TARGET_DIR")}
    views = {}
    for member in MEMBERS:
        with checks.judged(f"{member}: its own cargo view", "private-target"):
            meta = json.loads(cargo("metadata", "--no-deps", "--format-version", "1", "--offline",
                                    cwd=root / member, env=env).stdout)
            views[member] = {"workspace_root": Path(meta["workspace_root"]).resolve(),
                             "target_directory": Path(meta["target_directory"]).resolve()}
    shared = root.resolve() / "target"
    checks.check("built from its own directory with no target set, each member builds in the root workspace "
                 "into its one target, not one of its own",
                 len(views) == len(MEMBERS) and all(v["workspace_root"] == root.resolve()
                                                    and v["target_directory"] == shared for v in views.values()),
                 "private-target", {m: {k: str(Path(v).relative_to(root.resolve())) if Path(v).is_relative_to(root.resolve())
                                        else "(outside the repository)" for k, v in view.items()}
                                    for m, view in views.items()})
    return views


def outside_views(checks, root, cargo, outside):
    """A crate the workspace leaves out still builds alone from its own directory."""
    joined = []
    for crate in outside:
        if not (root / crate / "src").is_dir():
            continue  # a release profile or a manifest without sources; cargo builds it only from a staged copy
        done = cargo("metadata", "--no-deps", "--format-version", "1", "--offline", cwd=root / crate, check=False)
        if done.returncode or Path(json.loads(done.stdout)["workspace_root"]).resolve() != (root / crate).resolve():
            joined.append(crate)
    checks.equal("every crate left out of the workspace is still its own workspace", joined, [], "members")


def graph_section(checks, root, cargo, outside):
    """The root's metadata, as cargo reads it from the committed lock."""
    cargo.fetch()
    meta = json.loads(cargo.graph().stdout)
    packages = {p["id"]: p for p in meta["packages"]}
    local = {pid: p for pid, p in packages.items() if p["source"] is None}

    def where(package):
        return Path(package["manifest_path"]).resolve().parent.relative_to(root.resolve()).as_posix()
    members = {where(packages[pid]): packages[pid]["name"] for pid in meta["workspace_members"]}
    checks.equal("cargo metadata lists the six retained units as the workspace's members, by path and package",
                 members, MEMBERS, "members")
    # A release profile under releases/ shares its member's package name, so members' names are not
    # evidence of a left-out crate; where a package comes from is checked by path below.
    left_names = sorted({toml(root / crate / "Cargo.toml")["package"]["name"] for crate in outside
                         if "package" in toml(root / crate / "Cargo.toml")} - {SDK, *MEMBERS.values()})
    present = sorted({p["name"] for p in packages.values()} & set(left_names))
    checks.equal("no crate left out of the build graph is in it, as a member or a dependency", present, [], "members")
    resolve = {node["id"]: node for node in meta["resolve"]["nodes"]}
    reachable, stack = set(), list(meta["workspace_members"])
    while stack:
        pid = stack.pop()
        if pid not in reachable:
            reachable.add(pid)
            stack += [dep["pkg"] for dep in resolve[pid]["deps"]]
    checks.equal("every package in the graph is a member's dependency", sorted(set(packages) - reachable), [], "members")

    sdks = signed_sdks(root)
    shared = {}
    for member, (contract, version, crate, digest) in sorted(sdks.items()):
        pid = next(pid for pid in meta["workspace_members"] if where(packages[pid]) == member)
        used = [dep["pkg"] for dep in resolve[pid]["deps"] if packages[dep["pkg"]]["name"] == SDK]
        own = {p["name"]: p.get("checksum") for p in toml(root / member / "Cargo.lock")["package"] if p["name"] == SDK}
        entry = {"member": member, "contract": contract, "version": version, "crate_sha256": sha(crate.read_bytes())}
        ok = len(used) == 1 and packages[used[0]]["version"] == version and entry["crate_sha256"] == digest == own.get(SDK)
        if ok:
            path = entry["path"] = where(packages[used[0]]) if packages[used[0]]["source"] is None else None
            ok = path == f"vendor/{SDK}-{version}" and tree_files(root / path) == crate_members(crate)
        shared[member] = entry
        checks.check(f"{member} builds against the SDK its signed contract pins, {version}: that signed crate byte "
                     "for byte, unpacked under vendor/, and the member's own lock pins its SHA-256", ok,
                     "members", entry)
    sdk_paths = {entry.get("path") for entry in shared.values()}
    strays = sorted(where(p) for pid, p in local.items() if pid not in meta["workspace_members"] and where(p) not in sdk_paths)
    checks.equal("every local package in the graph is a member or the signed SDK a member needs", strays, [], "members")
    return meta, packages, shared


def recording_toolchain(base):
    """A cargo, rustc and rustup that only record each call, in a folder to put first on PATH, and the file the
    calls go to: whatever starts one by name, in this process or a child, starts no real one."""
    fake, calls = base / "bin", base / "toolchain-calls.txt"
    fake.mkdir(parents=True)
    for program in TOOLCHAIN:
        (fake / program).write_text(f'#!/bin/sh\necho "{program} $*" >> "{calls}"\nexit 1\n', encoding="utf-8")
        (fake / program).chmod(0o755)
    return fake, calls


def nested_run(root, work, label, slot, *patches):
    """run() from its entry, as ci/check.py starts it, with patches applied, into work/label: inside this run's
    build slot, which it inherits as this run verified it (the core tools load once a process), starting no run
    of its own, and downloading no published package, so its package check fails. Returns its assertions and
    its members receipt."""
    out = work / label
    out.mkdir()

    def no_package(tag, name):
        raise RuntimeError("a nested run downloads no published package")
    with contextlib.ExitStack() as stack:
        for patch in [mock.patch.dict(os.environ, {NESTED: "1"}),
                      mock.patch.dict(globals(), {"download": no_package, "held_slot": lambda *_: slot}), *patches]:
            stack.enter_context(patch)
        with contextlib.suppress(AssertionError):
            run(root, out)
    return [json.loads((out / name).read_text(encoding="utf-8")) for name in ("assertions.json", "workspace-members.json")]


def slot_fixture(checks, root, work):
    """ci/check.py EXT-072 started with no build slot, or with a token that holds none, is refused before its
    first cargo command: each such run finds a cargo that only records that it was called."""
    base = work / "no-slot"
    fake, calls = recording_toolchain(base)
    outcomes = {}
    for label, token in {"no-slot": None, "forged-slot": "0" * 32}.items():
        env = {k: v for k, v in os.environ.items() if k != "YUKI_V4_LEASE"}
        env.update({NESTED: "1", "PATH": str(fake) + os.pathsep + env.get("PATH", ""),
                    **({"YUKI_V4_LEASE": token} if token else {})})
        out = base / label
        done = subprocess.run([sys.executable, str(root / "ci/check.py"), CARD, "--out", str(out)], cwd=root, env=env,
                              capture_output=True, text=True, timeout=3600)
        failure = (out / "failure.txt").read_text(encoding="utf-8").strip() if (out / "failure.txt").is_file() else ""
        outcomes[label] = {"exit_code": done.returncode, "refusal": failure.splitlines()[-1:],
                           "cargo_calls": calls.read_text(encoding="utf-8").splitlines() if calls.is_file() else []}
        calls.unlink(missing_ok=True)
    checks.check("ci/check.py EXT-072 started with no build slot, or with a token that holds none, is refused before "
                 "its first cargo command, saying so", all(
                     o["exit_code"] and not o["cargo_calls"] and "build slot" in "".join(o["refusal"])
                     for o in outcomes.values()), detail=outcomes)


def staging_fixture(checks, root, work):
    """ci/package.py stages a build copy only where Cargo takes it as a workspace of its own, before it builds
    anything. One minimal crate, with a target, stages at an isolated place and is refused inside a workspace
    that takes it in; a copy cargo cannot locate at all, the same crate without its target, is refused as that
    failure and never counted as either. Cargo runs here without YUKI_RUST_CACHE_ROOT, so no cache setting of
    this run's reaches the fixture."""
    from package import stage
    crate = {"Cargo.toml": '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2024"\n',
             "src/main.rs": "fn main() {}\n",
             "rust-toolchain.toml": '[toolchain]\nchannel = "1.96.0"\nprofile = "minimal"\n'}
    base = work / "staging"
    files = {**{f"source/plugins/demo/{path}": text for path, text in crate.items()},
             **{f"source/plugins/bare/{path}": text for path, text in crate.items() if path != "src/main.rs"},
             "around/Cargo.toml": '[workspace]\nresolver = "3"\nmembers = ["scratch/*"]\n'}
    for path, text in files.items():
        (base / path).parent.mkdir(parents=True, exist_ok=True)
        (base / path).write_text(text, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "YUKI_RUST_CACHE_ROOT"}
    outcomes = {}
    for label, unit, place in [("isolated", "demo", base / "alone/demo"),
                               ("inside a workspace that takes it in", "demo", base / "around/scratch/demo"),
                               ("without a target", "bare", base / "alone/bare")]:
        try:
            stage(base / "source", {"unit_id": unit, "path": f"plugins/{unit}", "source": {}}, place, env)
            outcomes[label] = "staged"
        except Exception as error:
            outcomes[label] = f"{type(error).__name__}: {error}"
    checks.check("ci/package.py stages a minimal crate's build copy at an isolated place, which cargo takes as a "
                 "workspace of its own", outcomes["isolated"] == "staged", detail=outcomes)
    checks.check("ci/package.py refuses the same crate's build copy inside a workspace that takes it in, before any "
                 "build", outcomes["inside a workspace that takes it in"].startswith("ValueError: "), detail=outcomes)
    checks.check("ci/package.py refuses a build copy cargo cannot locate as that cargo failure, never as a copy inside "
                 "another workspace", outcomes["without a target"].startswith("RuntimeError: "), detail=outcomes)


def alone_section(checks, root, cargo):
    """Each member, checked and copied out of the workspace as ci/package.py stages it, still resolves from
    its own manifest and lock: the workspace builds the unit, and its release unit still builds alone."""
    from package import stage
    from units import load_catalog, validate_unit
    units = {unit["path"]: unit for unit in load_catalog(root).values()}
    failed = {}
    for member in MEMBERS:
        with checks.judged(f"{member}: built alone"), tempfile.TemporaryDirectory(prefix="ext072-alone-") as tmp:
            unit = units[member]
            validate_unit(root, unit)
            copy = Path(tmp) / "unit"
            stage(root, unit, copy, dict(os.environ))
            if not unit["source"].get("sdk_contract"):
                cargo.fetch(cwd=copy)
            done = cargo.graph(copy, check=False)
            if done.returncode or Path(json.loads(done.stdout)["workspace_root"]).resolve() != copy.resolve():
                failed[member] = done.stderr[-600:] or "its copy resolved inside another workspace"
    checks.equal("each member, checked and copied alone out of the workspace as ci/package.py builds it, still "
                 "resolves from its own manifest and lock", failed, {})


def registry_crates(lock):
    """Each registry crate a parsed Cargo.lock holds, as (source, name, version, checksum)."""
    return {(p["source"], p["name"], p["version"], p.get("checksum")) for p in lock["package"] if p.get("source")}


def baseline_lock(root, name):
    """A baseline lock's bytes: the working tree's, or for SETUP_BASE git's at 80c5a9e, else the copy under
    tests/fixtures/EXT-072 that a snapshot without git carries."""
    if name != SETUP_BASE:
        return (root / name).read_bytes()
    shown = subprocess.run(["git", "-C", str(root), "show", "80c5a9e:tools/yuki-setup/Cargo.lock"],
                           capture_output=True) if shutil.which("git") else None
    return shown.stdout if shown and shown.returncode == 0 else (root / SETUP_COPY).read_bytes()


def registry_baseline(root):
    """{"locks": {baseline: its SHA-256 now}, "crates": every registry crate the baselines hold}. The caller
    checks each SHA-256 against its pin, so a baseline that moved fails rather than vouches."""
    locks, crates = {}, set()
    for name in BASELINE_LOCKS:
        data = baseline_lock(root, name)
        locks[name] = sha(data)
        if name.endswith(("Cargo.lock", "@80c5a9e")):  # contracts.lock pins the handshake preview, no crate
            crates |= registry_crates(tomllib.loads(data.decode("utf-8")))
    return {"locks": locks, "crates": crates}


def unseen_crates(lock, baseline):
    """Each registry crate of a parsed lock that no baseline holds at its source, name, version and checksum."""
    return sorted(f"{name} {version}" for _, name, version, _ in registry_crates(lock) - baseline["crates"])


def provenance_fixture(checks, root):
    """The root lock is judged against the pinned baselines alone, by source, name, version and checksum: a
    crate that differs from every baseline in any one of them is found."""
    baseline = registry_baseline(root)
    checks.equal("the root lock's crates are judged against immutable baselines alone: the signed Release locks, "
                 "the five plugins' own locks and contracts.lock at their pinned SHA-256, and tools/yuki-setup's "
                 "lock as it was at 80c5a9e, never as this card edits it",
                 sorted(baseline["locks"]), sorted(BASELINE_LOCKS), "members")
    lock = toml(root / "Cargo.lock")
    first = next(p for p in lock["package"] if p.get("source"))
    for field, value in {"source": "registry+https://example.invalid/index", "checksum": "0" * 64,
                         "version": "999.0.0"}.items():
        changed = {"package": [dict(p, **{field: value}) if p is first else p for p in lock["package"]]}
        checks.equal(f"a root lock crate whose {field} no baseline holds is found", unseen_crates(changed, baseline),
                     [f"{first['name']} {value if field == 'version' else first['version']}"], "members")


def gate_fixture(checks, root, work, slot):
    """ci/check.py EXT-072 with a root lock that names a crate no baseline holds starts no cargo, rustc or rustup,
    for any command, fixtures included, and downloads no crate: from run()'s entry, every such start finds only a
    recording in its place. Its receipt still names the crate, and its provenance check fails."""
    import handshake_cargo
    lock = toml(root / "Cargo.lock")
    first = next(p for p in lock["package"] if p.get("source"))
    changed = dict(lock, package=[dict(p, checksum="0" * 64) if p is first else p for p in lock["package"]])
    read, downloads = toml, []
    fake, calls = recording_toolchain(work / "broken-lock-toolchain")

    def no_download(package):
        downloads.append(f"{package['name']} {package['version']}")
        raise RuntimeError("the fixture downloads no crate")
    rows, receipt = nested_run(
        root, work, "broken-lock", slot,
        mock.patch.dict(globals(), {"toml": lambda path: changed if Path(path) == root / "Cargo.lock" else read(path)}),
        mock.patch.dict(os.environ, {"PATH": str(fake) + os.pathsep + os.environ.get("PATH", "")}),
        mock.patch.object(handshake_cargo, "registry_crate", no_download))
    started = calls.read_text(encoding="utf-8").splitlines() if calls.is_file() else []
    unseen = (receipt.get("lock") or {}).get("unseen")
    failed = [row["name"] for row in rows if not row["passed"]]
    checks.check("ci/check.py EXT-072 with a root lock that names a crate no baseline holds starts no cargo of any "
                 "kind, fixtures included, and downloads no crate; its receipt names the crate",
                 not started and not downloads and unseen == {"Cargo.lock": [f"{first['name']} {first['version']}"]},
                 "members", {"started": started, "downloads": downloads, "unseen": unseen, "failed": failed})


def out_scan_fixture(checks, root, work, slot):
    """A build that writes a target directory under --out, as one does with CARGO_TARGET_DIR there, fails the
    scan of --out: from run()'s entry, with the workspace's checks standing in for a build that makes it."""
    target = work / "target-under-out" / "target"

    def building(*args):
        (Path(os.environ["CARGO_TARGET_DIR"]) / "ci").mkdir(parents=True)
    rows, _ = nested_run(root, work, "target-under-out", slot,
                         mock.patch.dict(globals(), {"workspace_section": building}),
                         mock.patch.dict(os.environ, {"CARGO_TARGET_DIR": str(target)}))
    scan = [row for row in rows if row["name"] == OUT_SCAN]
    checks.check("a build that makes a target directory under --out, through CARGO_TARGET_DIR there, fails the scan "
                 "of --out", target.is_dir() and [row["passed"] for row in scan] == [False]
                 and "'target'" in scan[0].get("detail", ""), detail={"target_made": target.is_dir(), "scan": scan})


def fetch_fixture(checks, root):
    """The case fetches and resolves for the host it builds on, as ci/package.py does: a cargo cache that holds
    only the host's crates, with no network past it, serves its fetch and its locked metadata."""
    host, run_, seen = "fixture-host", subprocess.run, []

    def host_only(command, *args, **kwargs):
        name = Path(command[0]).name
        if name == "rustc":
            return subprocess.CompletedProcess(command, 0, f"rustc 1.96.0\nhost: {host}\nrelease: 1.96.0\n", "")
        if name != "cargo":
            return run_(command, *args, **kwargs)
        seen.append(command[1:])
        flag = {"fetch": "--target", "metadata": "--filter-platform"}.get(command[1])
        ok = flag in command and command[command.index(flag) + 1:][:1] == [host]
        return subprocess.CompletedProcess(command, 0 if ok else 101, "{}" if ok else "",
                                           "" if ok else "error: windows-sys v0.61.2 is not in the cargo cache, "
                                                         "and the network is off")
    error = None
    with mock.patch.object(subprocess, "run", host_only):
        try:
            cargo = Cargo(root, [])
            cargo.fetch()
            cargo.graph()
        except RuntimeError as raised:
            error = raised
    checks.check("the case's fetch and locked metadata are for the host it builds: a cache with only the host's "
                 "crates and no network serves them", error is None, "members",
                 {"error": str(error)[:600], "commands": seen})


def lock_section(checks, root):
    """Before anything is fetched: every registry crate the root lock and each member's own lock name comes
    from an immutable baseline, at its source, name, version and checksum, and each member's lock agrees
    with the root's on the crates it uses. Returns whether all of that holds, and the lock's receipt."""
    start = len(checks.rows)
    baseline = registry_baseline(root)
    checks.equal("each baseline lock has the SHA-256 this card found at 80c5a9e: the signed Release locks, the five "
                 "plugins' own locks, contracts.lock, and tools/yuki-setup's lock before this card",
                 baseline["locks"], BASELINE_LOCKS, "members")
    checks.equal("the copy of tools/yuki-setup's 80c5a9e lock, read where a snapshot carries no git, has its bytes",
                 sha((root / SETUP_COPY).read_bytes()), BASELINE_LOCKS[SETUP_BASE], "members")
    lock = toml(root / "Cargo.lock")
    unseen = {path: found for path in ["Cargo.lock", *(f"{m}/Cargo.lock" for m in MEMBERS)]
              if (found := unseen_crates(toml(root / path), baseline))}
    checks.equal("every registry crate in the root lock and in each member's own lock is one an immutable baseline "
                 "holds, at its source, name, version and checksum", unseen, {}, "members")
    entries, differ = registry_crates(lock), {}
    for member in MEMBERS:
        own = {crate for crate in registry_crates(toml(root / member / "Cargo.lock")) if crate[1] != SDK}
        if moved := sorted(f"{name} {version}" for _, name, version, _ in own - entries):
            differ[member] = moved
    checks.equal("each member's own lock and the root lock agree on every registry crate the member uses",
                 differ, {}, "members")
    receipt = {"packages": len(lock["package"]), "baselines": baseline["locks"], "baseline_crates": len(baseline["crates"]),
               "unseen": unseen, "member_locks_differ": differ}
    return all(row["passed"] for row in checks.rows[start:]), receipt


def test_run(stdout, exit_code):
    """What one cargo test run printed: each test passed or failed, by its full path, and its result lines."""
    found = [re.fullmatch(r"test (.+?)(?: - should panic)? \.\.\. (ok|FAILED)", line) for line in stdout.splitlines()]
    return {"exit_code": exit_code,
            "passed": sorted(m[1] for m in found if m and m[2] == "ok"),
            "failed": sorted(m[1] for m in found if m and m[2] == "FAILED"),
            "results": [line for line in stdout.splitlines() if line.startswith("test result:")]}


def validate_build(root, lock_hash, expected, binaries):
    if sha((root / "Cargo.lock").read_bytes()) != lock_hash:
        raise ValueError("stale lock")
    if set(binaries) != expected:
        raise ValueError("missing member")
    for path in binaries.values():
        with path.open("rb") as stream:
            header = stream.read(20)
        if header[:6] != b"\x7fELF\x02\x01" or header[18:20] != b"\x3e\x00":
            raise ValueError("wrong architecture")


def timed_build(root, cargo, scope, env, timings):
    args = ("--workspace",) if scope == "workspace" else ("-p", scope)
    expected = set(MEMBERS.values()) if scope == "workspace" else {scope}
    lock_hash = sha((root / "Cargo.lock").read_bytes())
    for temperature in ("cold", "warm"):
        start = time.monotonic_ns()
        result = cargo("build", *args, "--profile", "ci", "--locked", "--offline",
                       "--message-format", "json", env=env)
        elapsed = time.monotonic_ns() - start
        messages = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
        units = [m for m in messages if m["reason"] == "compiler-artifact"]
        binaries = {m["target"]["name"]: Path(m["executable"]) for m in units if m["executable"]}
        validate_build(root, lock_hash, expected, binaries)
        compiled = sum(not m["fresh"] for m in units)
        timings.append(dict(scope=scope, cache=temperature, elapsed_ns=elapsed, compiled=compiled,
                            fresh=len(units)-compiled, lock_sha256=lock_hash,
                            binaries={name: sha(path.read_bytes()) for name, path in binaries.items()}))
        if temperature == "cold":
            cold = result
            if compiled != len(units):
                raise ValueError("cold build reused artifacts")
        elif compiled or timings[-1]["binaries"] != timings[-2]["binaries"]:
            raise ValueError("warm build did not reuse identical binaries")
    return cold


def build_section(checks, root, cargo, packages, timings):
    """Use an empty target for the single package and release it before the workspace build."""
    if cargo.host() != "x86_64-unknown-linux-gnu":
        raise ValueError("expected Linux amd64")
    with tempfile.TemporaryDirectory(dir=os.environ["CARGO_TARGET_DIR"]) as directory:
        target = Path(directory)
        timed_build(root, cargo, "yuki-setup", dict(os.environ, CARGO_TARGET_DIR=directory), timings)
        wrong = target / "arm64"
        wrong.write_bytes(b"\x7fELF\x02\x01" + bytes(12) + b"\xb7\x00")
        lock = sha((root / "Cargo.lock").read_bytes())
        for reason, digest, files in [("stale lock", "0"*64, {"setup": wrong}),
                                      ("missing member", lock, {}),
                                      ("wrong architecture", lock, {"setup": wrong})]:
            try:
                validate_build(root, digest, {"setup"}, files)
            except ValueError as exc:
                checks.equal("reject cached output with " + reason, str(exc), reason, "members")
            else:
                raise AssertionError(reason)
    built = timed_build(root, cargo, "workspace", None, timings)
    harness = cargo("test", "--workspace", "--profile", "ci", "--locked", "--offline", "--no-run",
                    "--message-format", "json")
    artifacts, programs, units = {}, {}, {"compiled": 0, "fresh": 0}
    for line in (built.stdout + harness.stdout).splitlines():
        message = json.loads(line) if line.startswith("{") else {}
        if message.get("reason") != "compiler-artifact":
            continue
        units["fresh" if message.get("fresh") else "compiled"] += 1
        files = set(message.get("filenames") or []) | ({message["executable"]} if message.get("executable") else set())
        artifacts.setdefault(message["package_id"], set()).update(files)
        if message.get("executable") and "bin" in message["target"]["kind"] and not message["profile"]["test"]:
            programs.setdefault(packages[message["package_id"]]["name"], set()).add(Path(message["executable"]).stem)
    tests = {}
    for member, name in MEMBERS.items():
        done = cargo("test", "-p", name, "--profile", "ci", "--locked", "--offline", "--no-fail-fast", check=False)
        tests[member] = test_run(done.stdout, done.returncode)
    summary = member_tests(tests)
    checks.check("every member's own Rust tests pass in the shared target; those that ran none are listed apart",
                 summary["ok"], "members", {m: (t["exit_code"], t["failed"]) for m, t in tests.items()},
                 observed={"ran": summary["ran"], "ran_none": summary["ran_none"]})
    return artifacts, programs, tests, units


def gateway_identity(root, tag, programs, read):
    """{field: what disagrees} among a published gateway package's plugin.toml, its member's plugin.toml
    (the one ci/package.py packages) and the program the workspace builds for that member: the plugin's id,
    its platform and the program the Host launches. programs: {package: the programs built for it}. read
    gives a file's bytes by its path in the repository."""
    expected = GATEWAYS[tag]
    unit = expected["unit"]
    published = tomllib.loads(read(f"releases/{unit.split('/')[-1]}/{expected['version']}/plugin.toml").decode())
    packaged = tomllib.loads(read(f"{unit}/plugin.toml").decode())
    package = tomllib.loads(read(f"{unit}/Cargo.toml").decode())["package"]["name"]
    rows = {"id": {"published": published["id"], "packaged": packaged["id"]},
            "platform": {"published": published.get("platform"), "packaged": packaged.get("platform")},
            "program": {"published": published["program"], "packaged": packaged["program"],
                        "built": sorted(programs.get(package, ()))}}
    return {field: row for field, row in rows.items()
            if any(value != ([expected[field]] if source == "built" else expected[field]) for source, value in row.items())}


def named_tests(run, named):
    """The tests named in named ({what they hold: [test]}) that run did not pass: missing from it, or failed."""
    names = sorted({name for tests in named.values() for name in tests})
    return {"missing": [n for n in names if n not in run["passed"] and n not in run["failed"]],
            "failed": [n for n in names if n in run["failed"]]}


def member_tests(tests):
    """Whether every member's Rust tests passed, how many each ran, by the counts cargo test reports, and the
    members that ran none: participation has no #[test], so its run only proves its harnesses start."""
    ran = {}
    for member, run in tests.items():
        counts = [re.search(r"(\d+) passed; (\d+) failed", line) for line in run["results"]]
        ran[member] = sum(int(c[1]) + int(c[2]) for c in counts if c)
    return {"ok": all(run["exit_code"] == 0 and not run["failed"] and run["results"] for run in tests.values()),
            "ran": {member: n for member, n in ran.items() if n},
            "ran_none": [member for member, n in ran.items() if not n]}


def gateway_fixture(checks, root):
    """A member's identity check goes red on a packaged manifest that names another program, and its test
    check on a run without the named tests, however their names look."""
    tag = "plugin/telegram/v0.1.0"

    def renamed(path):
        data = (root / path).read_bytes()
        return data.replace(b'program = "yuki-telegram"', b'program = "yuki-telegram-renamed"') \
            if path == "plugins/telegram/plugin.toml" else data
    checks.equal("a gateway member whose packaged manifest names another program than its published one is found",
                 sorted(gateway_identity(root, tag, {"yuki-telegram": {"yuki-telegram"}}, renamed)), ["program"],
                 "gateway-identity")
    run = {"passed": ["social::tests::scope_chat_and_native_words_alone"], "failed": []}
    checks.equal("a gateway member whose run lacks its named scope and native-ID tests is found, though other "
                 "tests share their words", named_tests(run, GATEWAY_TESTS[tag]),
                 {"missing": sorted({n for names in GATEWAY_TESTS[tag].values() for n in names}), "failed": []},
                 "gateway-identity")


def tests_fixture(checks):
    """A member whose Rust tests ran none is listed apart, never counted as one whose tests pass."""
    none = "test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s"
    runs = {m: {"exit_code": 0, "passed": [], "failed": [], "results": [none]} for m in MEMBERS}
    summary = member_tests(runs)
    checks.equal("members whose Rust tests ran none are listed apart, and none counts as a member that ran tests",
                 (summary["ran"], summary["ran_none"]), ({}, list(MEMBERS)), "members")
    # cargo test's own lines: each test's full path is what named_tests looks for, nothing around it.
    printed = ("\nrunning 3 tests\ntest social::tests::recall_keeps_the_original_bot_and_native_message ... ok\n"
               "test media::tests::a_panic - should panic ... ok\ntest ingress::tests::other ... FAILED\n\n"
               "test result: FAILED. 2 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.01s\n")
    run = test_run(printed, 101)
    checks.equal("each test cargo prints as passed or failed is read by its full path alone",
                 (run["passed"], run["failed"], run["results"], named_tests(run, GATEWAY_TESTS["plugin/telegram/v0.1.0"])),
                 (["media::tests::a_panic", "social::tests::recall_keeps_the_original_bot_and_native_message"],
                  ["ingress::tests::other"], [printed.splitlines()[-1]],
                  {"missing": ["social::tests::binds_the_original_reply_only_to_the_first_part"], "failed": []}),
                 "gateway-identity")


def gateway_member_section(checks, root, programs, tests):
    for tag, expected in GATEWAYS.items():
        checks.equal(f"{tag}: its member's packaged plugin.toml, its published one and the program the workspace "
                     "builds into the shared target agree on id, platform and program",
                     gateway_identity(root, tag, programs, lambda path: (root / path).read_bytes()), {},
                     "gateway-identity")
        checks.equal(f"{tag}: its member's named scope and native-ID tests ran and passed in the shared target",
                     named_tests(tests[expected["unit"]], GATEWAY_TESTS[tag]), {"missing": [], "failed": []},
                     "gateway-identity")


def graph_bytes(meta, packages, artifacts, root, shared):
    """Each package's source and build bytes, and what each crate held in several versions costs."""
    home = Path(os.environ.get("CARGO_HOME", Path.home() / ".cargo"))
    crates = {p.name: p.stat().st_size for p in (home / "registry/cache").glob("*/*.crate")}
    sdk_crates = {entry["version"]: entry for entry in shared.values()}
    rows = {}
    for pid, package in packages.items():
        name, version = package["name"], package["version"]
        if package["source"]:
            source = crates.get(f"{name}-{version}.crate")
        elif name == SDK and version in sdk_crates:
            source = (root / sdk_crates[version]["contract"]).parent.joinpath(f"{SDK}-{version}.crate").stat().st_size
        else:
            source = None  # a member: its sources are the repository's
        sizes = {f: os.stat(f).st_size for f in artifacts.get(pid, ()) if os.path.isfile(f)}
        rows[f"{name}@{version}"] = {"kind": "member" if pid in meta["workspace_members"] else
                                     "registry" if package["source"] else "path",
                                     "crate_bytes": source, "build_bytes": sum(sizes.values()), "build_files": len(sizes)}
    by_name = {}
    for key, row in rows.items():
        by_name.setdefault(key.rsplit("@", 1)[0], {})[key.rsplit("@", 1)[1]] = row
    duplicates = {}
    for name, versions in sorted(by_name.items()):
        if len(versions) > 1:
            build = [row["build_bytes"] for row in versions.values()]
            source = [row["crate_bytes"] or 0 for row in versions.values()]
            duplicates[name] = {"versions": sorted(versions), "extra_build_bytes": sum(build) - max(build),
                                "extra_crate_bytes": sum(source) - max(source),
                                "why": "each member keeps the SDK its signed contract pins" if name == SDK
                                else "dependencies need versions in different semver-compatible ranges"}
    return {"packages": dict(sorted(rows.items())),
            "totals": {"packages": len(rows), "registry": sum(r["kind"] == "registry" for r in rows.values()),
                       "crate_bytes": sum(r["crate_bytes"] or 0 for r in rows.values()),
                       "build_bytes": sum(r["build_bytes"] for r in rows.values())},
            "duplicates": duplicates,
            "duplicate_cost": {"extra_build_bytes": sum(d["extra_build_bytes"] for d in duplicates.values()),
                               "extra_crate_bytes": sum(d["extra_crate_bytes"] for d in duplicates.values())},
            "note": "build_bytes are the files cargo reported for each package in this run's ci build and test "
                    "harness build, as found in the shared target; crate_bytes the downloaded .crate, or the signed "
                    "SDK crate for an SDK the workspace takes from a path"}


def scannable(folder):
    """Each crate manifest and target directory under folder, by its path there: what the repository scans count."""
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*")
                  if p.name == "Cargo.toml" or (p.name == "target" and p.is_dir()))


def fixtures(checks, root, work, slot, proven):
    """Every fixture that shows a check going red on the fault it guards against, each writing under work, the
    run's private temporary folder, never under --out. A run a fixture starts starts none of its own. The one
    that starts cargo runs only when the root lock's provenance held (proven)."""
    private_target_fixture(checks, work)
    if not os.environ.get(NESTED):
        slot_fixture(checks, root, work)
        with checks.judged("a root lock whose provenance fails, from the run's entry", "members"):
            gate_fixture(checks, root, work, slot)
        with checks.judged("a target directory under --out"):
            out_scan_fixture(checks, root, work, slot)
    with checks.judged("the core tools carried where git cannot run"):
        carried_fixture(checks, root, work, slot)
    if proven:
        with checks.judged("a build copy where cargo cannot take it alone"):
            staging_fixture(checks, root, work)
    with checks.judged("the root lock's provenance", "members"):
        provenance_fixture(checks, root)
    with checks.judged("the case's fetch on a cache with only the host's crates", "members"):
        fetch_fixture(checks, root)
    with checks.judged("the gateway members' checks", "gateway-identity"):
        gateway_fixture(checks, root)
    with checks.judged("the published gateway set", "gateway-identity"):
        gateway_set_fixture(checks, root, work)
    with checks.judged("unpublished candidates under releases/", "gateway-identity"):
        candidate_fixture(checks, root, work)
    with checks.judged("the gateway receipt's check", "gateway-identity"):
        receipt_fixture(checks, root)
    with checks.judged("the members' test summary", "members"):
        tests_fixture(checks)


def workspace_section(checks, root, cargo, report, proven):
    """What the repository itself states, then, only when the root lock's provenance held (proven), all that
    cargo answers for the workspace: a lock that fails it stops the run before any crate is downloaded or cargo
    fetches, resolves or builds anything. report gets the members' receipt ("members"), the graph's ("graph"),
    the crates left out ("excluded") and the members' test summary ("tests")."""
    members_report, outside = report["members"], []
    with checks.judged("the members' private targets", "private-target"):
        checks.equal("no member holds a private target directory, at any depth", private_targets(root, MEMBERS),
                     [], "private-target")
    with checks.judged("the root manifest", "members"):
        manifest, outside = manifest_section(checks, root)
        report["excluded"] = outside
        members_report["excluded"] = [{"path": c, "reason": left_reason(c)} for c in outside]
        members_report["profiles"] = manifest.get("profile")
    if not proven:
        checks.check("cargo fetches, resolves and builds only from a root lock whose provenance holds: this run "
                     "downloaded, fetched and built nothing", False, "members", "the root lock's provenance failed")
        return
    own_views(checks, root, cargo)
    with checks.judged("crates left out of the workspace", "members"):
        outside_views(checks, root, cargo, outside)
    meta = None
    with checks.judged("the workspace graph", "members"):
        meta, packages, shared = graph_section(checks, root, cargo, outside)
        members_report["members"] = [{"path": m, "package": n, "sdk": shared.get(m)} for m, n in MEMBERS.items()]
        members_report["shared_libraries"] = sorted({(e["version"], e.get("path")) for e in shared.values()})
    alone_section(checks, root, cargo)
    if meta is not None:
        with checks.judged("the workspace build", "gateway-identity"):
            artifacts, programs, tests, units = build_section(checks, root, cargo, packages,
                                                              members_report.setdefault("timings", []))
            gateway_member_section(checks, root, programs, tests)
            report["tests"] = summary = member_tests(tests)
            members_report["tests"] = {m: {"ran": summary["ran"].get(m, 0), "passed": len(t["passed"]),
                                           "failed": t["failed"], "results": t["results"]}
                                       for m, t in tests.items()}
            members_report["tests_ran_none"] = summary["ran_none"]
            report["graph"] = {"card": CARD, "units_this_run": units,
                               **graph_bytes(meta, packages, artifacts, root, shared)}
    else:
        checks.check("the workspace builds and its members' tests run in the shared target", False,
                     "gateway-identity", "the workspace graph could not be read")
    with checks.judged("the members' private targets after the build", "private-target"):
        checks.equal("after the build, no member holds a private target directory", private_targets(root, MEMBERS),
                     [], "private-target")


def run(root, output):
    checks = Checks()
    transcript = []
    cargo = Cargo(root, transcript)
    sys.path[:0] = [str(root / "ci/v4"), str(root / "ci")]
    import phase0
    report = {"members": {"card": CARD, "members": [], "excluded": [], "shared_libraries": [], "lock": None},
              "graph": {"card": CARD, "status": "not measured: the workspace graph could not be read"},
              "excluded": [], "tests": {}}
    parity = {"card": CARD}
    slot, gateways, proven = None, {}, False
    try:
        slot = held_slot(root, CARD)  # before anything else runs, cargo above all
        # Before anything that starts cargo, fixtures included: a lock that fails it starts none.
        with checks.judged("the root lock", "members"):
            proven, report["members"]["lock"] = lock_section(checks, root)
        # Out of --out and gone before any repository scan, so --out inside the repository changes nothing.
        with tempfile.TemporaryDirectory(prefix="ext072-fixtures-") as work:
            fixtures(checks, root, Path(work), slot, proven)
        with checks.judged("the published packages' pins", "published-sha"):
            parity["releases"] = published_section(checks, root, phase0)
        with checks.judged("the published gateway packages' identity", "gateway-identity"):
            parity["gateways"] = gateways = gateway_release_section(checks, root)
        with checks.judged("the gateway receipt", "gateway-identity"):
            gateway_receipt(checks, gateways)
        workspace_section(checks, root, cargo, report, proven)
        # After the build, so a target it made under --out, as CARGO_TARGET_DIR there would have it, is found.
        checks.equal(OUT_SCAN, scannable(output), [])
    finally:
        places = sorted({(str(p), name) for name, p in [
            ("{output}", output), ("{output}", output.resolve()), ("{repo}", root), ("{repo}", root.resolve()),
            *(("{" + key + "}", Path(os.environ[key])) for key in ("CARGO_TARGET_DIR", "CARGO_HOME", "TMPDIR")
              if os.environ.get(key)), ("{home}", Path.home())]}, key=lambda pair: -len(pair[0]))
        report["members"]["build_slot"] = slot
        write(output, "workspace-members.json", report["members"], places)
        write(output, "dependency-graph-bytes.json", report["graph"], places)
        write(output, "published-plugin-parity.json", parity, places)
        write(output, "cargo-transcript.json", transcript, places)
        write(output, "assertions.json", checks.rows, places)
        write(output, "v4-delta-assertions.json", {
            clause: {"requirement": text, "checks": [r for r in checks.rows if r.get("k00") == clause]}
            for clause, text in K00.items()}, places)
    failed = checks.failures()
    if failed:
        raise AssertionError(f"{len(failed)} of {len(checks.rows)} checks failed: " + "; ".join(failed))
    summary = report["tests"]
    return "workspace-receipt.json", {
        "status": "PASS", "card": CARD, "checks": len(checks.rows), "build_slot": slot, "members": list(MEMBERS),
        "excluded": report["excluded"],
        "tests": {"ran": summary.get("ran"), "ran_none": summary.get("ran_none"),
                  "note": "a member that ran no Rust test only shows its test harnesses build and start"},
        "gateways": {"checked": gateways.get("found"), "unpublished": gateways.get("unpublished"),
                     "card_count": gateways.get("card_count")}}
