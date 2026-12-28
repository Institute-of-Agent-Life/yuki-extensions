"""One verification and packaging path for this repository's Python units and its static web front end.

Python: a unit's wheel and sdist come from `uv build --no-sources --no-build-isolation`, with the interpreter named
on every uv command, in a build environment holding only the hatchling closure ci/tooling.lock.json pins by
SHA-256. A worker runs from an environment of its own, installed by hash from the unit's uv.lock and then its own
wheel, and is checked over stdio against the published SDK's peer. Static web: npm installs the front end's lock
into a copy of its sources, the build writes dist, the dist is stamped with the sources it came from, and the
copy, node_modules with it, is removed before the stage ends.

Each stage works in a Place, whose boundary is explicit rather than found by scanning afterwards: a new folder under
the controlled TMPDIR; an environment checked against yuki-core's K16 policy once npm's configuration variables are
read the way npm reads them; for its children a private environment, a HOME and XDG roots of the stage's own in that
folder and nothing that carries the K16 lease; every program checked for what it is before it runs; every child in a
process group the stage records, ends and waits out; and every stderr read from the moment its process starts. The
private HOME is audited after the stage and the units it builds checked for anything it left in them. run_stage() runs
a stage between yuki-core's K16 observations. yuki-core's budget module, where a function needs it, arrives as an
argument. ci/package.py builds Python units through python_wheel() in a formal_place(): the same precheck, in the K16
build slot this process inherited.
"""

import asyncio
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import traceback
import uuid
import zipfile
from pathlib import Path

from case_kit import lease_places, public

ROOT = Path(__file__).resolve().parents[2]
LOCK = Path(__file__).with_name("language.lock.json")
STAMP = ".yuki-dist.json"
# The three repositories' shared caches, the policy's shared_cache_and_temp with the temporaries beside a stage.
CACHES = ("CARGO_HOME", "UV_CACHE_DIR", "PIP_CACHE_DIR", "npm_config_cache", "ELECTRON_CACHE", "ELECTRON_BUILDER_CACHE",
          "PLAYWRIGHT_BROWSERS_PATH")
# What a packaging output or a stage's place must not hold once it is done: installed dependencies and package caches.
DEPENDENCIES = {"node_modules", ".venv", "site-packages", ".npm", "_cacache", ".pnpm-store", "__pypackages__"}


class Refused(Exception):
    """What the path will not take, and why."""


class CommandFailed(Refused):
    def __init__(self, record):
        self.record = record
        tail = (record["stderr"] or record["stdout"]).strip()[-1500:]
        super().__init__(f"{' '.join(record['command'][:4])} exited {record['exit_code']}: {tail}")


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_lock(path=LOCK):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def scripts_dir(env_dir):
    return Path(env_dir) / ("Scripts" if os.name == "nt" else "bin")


def env_python(env_dir):
    return scripts_dir(env_dir) / ("python.exe" if os.name == "nt" else "python")


# ---------------------------------------------------------------- toolchains


_FOUND = {}


def identity(python, place):
    """An interpreter's implementation and release, as it reports them, run as one of place's children."""
    done = place.run([python, "-I", "-c", "import json, platform, sys; "
                      "print(json.dumps([sys.implementation.name, platform.python_version()]))"],
                     place.work, timeout=60, check=False)
    return tuple(json.loads(done["stdout"])) if done["exit_code"] == 0 else (None, None)


def interpreter(lock, place):
    """The CPython the lock pins, which every uv command of the path names, so no .python-version above a unit, as
    one in a home folder above the controlled TMPDIR, can choose another: this process's interpreter when it is
    that CPython, else the one uv, run as one of place's children, finds for exactly that request, without
    downloading one."""
    want, implementation = lock["python"]["version"], lock["python"]["implementation"]
    if sys.implementation.name == implementation and "{}.{}".format(*sys.version_info[:2]) == want:
        return Path(sys.executable)
    if (implementation, want) not in _FOUND:
        done = place.run(["uv", "python", "find", "--no-project", f"{implementation}@{want}"], place.work,
                         timeout=60, check=False)
        found = Path(done["stdout"].strip()) if done["exit_code"] == 0 and done["stdout"].strip() else None
        name, release = identity(found, place) if found else (None, None)
        if name != implementation or not (release or "").startswith(want + "."):
            raise Refused(f"the language path runs on CPython {want}; this process is {sys.implementation.name} "
                          f"{platform.python_version()} and uv finds none: {done['stderr'].strip()[-300:]}")
        _FOUND[(implementation, want)] = found
    return _FOUND[(implementation, want)]


def platform_key():
    """This platform as the language lock names it: macos-arm64, linux-x86_64, linux-arm64."""
    system = {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")
    machine = platform.machine().lower()
    machine = {"amd64": "x86_64", "aarch64": "arm64"}.get(machine, machine)
    return f"{system}-{machine}"


def registered_toolchains(cfg):
    """The toolchain folders yuki-core's roots put first on this platform's PATH: where the operator installs them."""
    if not cfg:
        return []
    return [Path(p) for p in cfg["platforms"].get(cfg["platform"], {}).get("path_prepend", [])]


def approve(found, lock, cfg):
    """Marks uv, Node and npm approved or not by the very file, before anything runs it. uv by the SHA-256 the lock
    approves for this platform. Where the language lock names this platform's Node prefix, a node at
    <prefix>/bin/node when this host's roots register <prefix>/bin, and never a node in another folder the roots
    register, as Cargo's; else a node with the SHA-256 the lock approves. npm is approved when it is the npm-cli.js of
    that same Node install, with the lock's digest where the lock names one. A version string approves nothing."""
    uv = found.get("uv")
    if uv is not None:
        approved = lock["python"].get("approved", {}).get(platform_key(), {})
        by_digest = uv["sha256"] is not None and uv["sha256"] == approved.get("uv_sha256")
        uv.update(approved=by_digest, approved_by=(
            f"the SHA-256 the language lock approves for {platform_key()}" if by_digest else None))
    approvals = lock["node"].get("approved", {}).get(platform_key(), {})
    node, npm = found.get("node"), found.get("npm")
    prefix = Path(approvals["prefix"]) if approvals.get("prefix") else None
    registered = prefix is not None and any(f.resolve() == (prefix / "bin").resolve()
                                            for f in registered_toolchains(cfg))
    if node is not None:
        by_prefix = registered and node["real"] is not None and Path(node["real"]) == (prefix / "bin/node").resolve()
        by_digest = node["sha256"] is not None and node["sha256"] == approvals.get("node_sha256")
        node.update(approved=bool(by_prefix or by_digest), approved_by=(
            f"the Node prefix {prefix}, whose bin this host's roots register" if by_prefix else
            f"the SHA-256 the language lock approves for {platform_key()}" if by_digest else None))
    if npm is not None:
        beside = None
        if node is not None and node.get("approved"):
            beside = str(Path(node["real"]).parent.parent / "lib/node_modules/npm/bin/npm-cli.js")
        digest = approvals.get("npm_sha256")
        npm.update(approved=bool(beside and npm["real"] == beside and (digest is None or npm["sha256"] == digest)),
                   approved_by=f"the npm-cli.js of the approved node's install, {beside}" if beside else None)
    return found


def require(found):
    unapproved = [f"{name} at {t['real']} (SHA-256 {t['sha256']})" for name, t in found.items()
                  if "approved" in t and not t["approved"]]
    if unapproved:
        raise Refused("toolchains neither this host's registered toolchain nor approved by the language lock, so "
                      "none of them ran: " + ", ".join(unapproved) + "; a version string approves nothing")
    failed = [f"{name} at {t['real']} exited {t['probe_exit']}" for name, t in found.items()
              if t.get("probe_exit") not in (None, 0)]
    if failed:
        raise Refused("toolchains whose --version failed, so the path runs none of them: " + ", ".join(failed))
    wrong = {name: (t["version"], t["locked"]) for name, t in found.items() if not t["matches"]}
    if wrong:
        raise Refused("toolchains other than the lock pins: " + ", ".join(
            f"{name} {have or 'missing'} (pinned {want})" for name, (have, want) in wrong.items()))
    return found


def npm_config(env):
    """env with each npm configuration variable under one name, as npm reads its environment: any case of the
    npm_config_ prefix; the key lowercased, every underscore but a leading one read as a dash; a //registry key as
    it is; an empty value ignored. The name kept is npm_config_ and the key with its dashes as underscores, the
    spelling yuki-core's policy and the language lock name. Two spellings of one key with different values are a
    problem, since which one npm takes depends on the environment's order. Returns (env, problems)."""
    found, spelled, problems = {}, {}, []
    for name, value in env.items():
        if name[:11].lower() != "npm_config_":
            found[name] = value
            continue
        key = name[11:]
        if not key.startswith("//"):
            key = (key[:1] + key[1:].replace("_", "-")).lower()
        if value == "":
            continue
        kept = "npm_config_" + (key if key.startswith("//") else key.replace("-", "_"))
        if kept in spelled and found[kept] != value:
            problems.append(f"{spelled[kept]} and {name} both set npm's {key}, to different values")
        spelled.setdefault(kept, name)
        found[kept] = found.get(kept, value)
    return found, problems


# ---------------------------------------------------------------- stage places


def default_places(home, env=None, lock=None):
    """The platform's default cache and download places under home, where a tool that ignores the controlled
    variables would write: the names the audit gives what it finds in a stage's private HOME."""
    lock = lock or load_lock()
    key = {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")
    places = {name: Path(home) / relative for name, relative in lock["default_places"][key].items()}
    xdg = (env or {}).get("XDG_CACHE_HOME")
    if xdg and key == "linux":
        for name, relative in lock["default_places"][key].items():
            if relative.startswith(".cache/"):
                places[name + " (XDG_CACHE_HOME)"] = Path(xdg) / relative[len(".cache/"):]
    return places


def private_env(work):
    """A stage's own HOME, XDG roots and npm and pip configuration, in its place: the default cache, data and
    configuration places of every tool its children run are the stage's, inside the accounted TMPDIR, and no
    configuration of the user's reaches them. HOME is made empty; the rest is made by whatever writes there."""
    home, config = Path(work) / "home", Path(work) / "config"
    home.mkdir()
    config.mkdir()
    return {"HOME": str(home), "XDG_CACHE_HOME": str(home / ".cache"), "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_DATA_HOME": str(home / ".local/share"), "XDG_STATE_HOME": str(home / ".local/state"),
            "npm_config_userconfig": str(config / "npmrc"), "npm_config_globalconfig": str(config / "npmrc-global"),
            "PIP_CONFIG_FILE": os.devnull}


def snapshot(places):
    """Every entry under each place that exists, by path, with its size and modification time."""
    found = {}
    for name, top in places.items():
        entries = {}
        if top.exists():
            for folder, dirs, files in os.walk(top):
                for item in dirs + files:
                    path = Path(folder) / item
                    try:
                        st = path.lstat()
                        entries[str(path.relative_to(top))] = (st.st_size if item in files else 0, st.st_mtime_ns)
                    except OSError:
                        entries[str(path.relative_to(top))] = "unreadable"
        found[name] = {"path": str(top), "exists": top.exists(), "entries": entries}
    return found


def within(path, top):
    path, top = Path(path).resolve(), Path(top).resolve()
    return path == top or top in path.parents


def untracked(root, scope):
    """The ignored and untracked paths git lists under scope in root, or, where git cannot list them, every
    dependency or build folder found there by name."""
    if not scope:
        return set()
    done = subprocess.run(["git", "-C", str(root), "status", "--porcelain=v1", "--ignored=traditional",
                           "--untracked-files=normal", "--", *scope], capture_output=True, text=True)
    if done.returncode == 0:
        return {line[3:] for line in done.stdout.splitlines() if line[:2] in ("??", "!!")}
    found = set()
    for unit in scope:
        for folder, dirs, _ in os.walk(Path(root) / unit):
            for item in [d for d in dirs if d in DEPENDENCIES | {"dist", "build", "__pycache__"}]:
                found.add(str((Path(folder) / item).relative_to(root)) + "/")
                dirs.remove(item)
    return found


def group_gone(pgid):
    """No process of group pgid runs any more; one that exited and waits to be reaped runs nothing. Raises
    handshake_wire.Unconfirmed when killpg still finds the group and the process table cannot be read."""
    from handshake_wire import group_alive
    return not group_alive(pgid)


def end_group(pgid, leader=None, grace=5.0):
    """Ends process group pgid, SIGTERM first and SIGKILL after grace seconds, until no process of it runs; then
    reaps its leader when it is ours. A group the process table cannot show is signalled and waited out all the
    same, until killpg no longer finds it. Refused when one still runs, or its end cannot be confirmed, after both."""
    from handshake_wire import Unconfirmed
    why = None

    def gone():
        nonlocal why
        try:
            why = None
            return group_gone(pgid)
        except Unconfirmed as error:
            why = error
            return False
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 10.0)):
        if gone():
            break
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            pass  # gone() decides
        deadline = time.monotonic() + wait
        while not gone() and time.monotonic() < deadline:
            time.sleep(0.05)
    else:
        if not gone():
            raise Refused(f"process group {pgid}'s end cannot be confirmed after SIGKILL: {why}" if why else
                          f"process group {pgid} is still running after SIGKILL")
    if leader is not None:
        leader.wait()


def unconfirmed_alive(pgid):
    """Whether group pgid may still hold a process that runs: one whose end cannot be confirmed may."""
    from handshake_wire import unconfirmed_alive as alive
    return alive(pgid)


def process_table():
    """(pid, process group, command line) for every process. Refused when the process table cannot be read: that is
    no empty table."""
    try:
        done = subprocess.run(["ps", "-eo", "pid=,pgid=,args="], capture_output=True, text=True)
    except OSError as error:
        raise Refused(f"the process table cannot be read: {error}") from None
    if done.returncode or not done.stdout.strip():
        raise Refused(f"the process table cannot be read: ps exited {done.returncode}: {done.stderr.strip()[-300:]}")
    found = []
    for line in done.stdout.splitlines():
        pid, pgid, args = (line.split(None, 2) + ["", ""])[:3]
        if pid.isdigit() and pgid.isdigit():
            found.append((int(pid), int(pgid), args[:300]))
    return found


def processes_under(path):
    """The processes whose command line names path, as a diagnosis: a stage ends only the process groups it started,
    never a process for what its command line says."""
    return [f"{pid} {args}" for pid, _, args in process_table() if str(path) in args and pid != os.getpid()]


# The tools a place runs by name. Each is resolved to one absolute file, verified, and then run by that path alone,
# whatever the PATH or working folder: npm as the approved node running the npm-cli.js beside it.
TOOLS = ("uv", "node", "npm")


class Place:
    """One stage's place: a new folder under the controlled TMPDIR, the environment its tools get, and what the
    stage must not change outside it. Refused when env, its npm configuration read as npm reads it, sends a cache, a
    temporary folder, a venv or an npm prefix outside the host's controlled environment.

    The stage's children get the place's environment and no other: a HOME and XDG roots of the place's own, so a
    tool that ignores its cache variable writes into the place, which K16 measures, and the audit finds it there by
    reading that HOME whole; and nothing that carries the run's K16 lease. The user's real home is never read: what
    another program writes there is not the stage's. A child that ignores HOME and writes to an absolute path
    elsewhere is not observed. Every child starts in a process group of its own, which the place holds in groups
    until it has seen the group empty, and ends at the latest when it is reclaimed: a process that leaves its group
    is not the stage's to end, and is only named."""

    def __init__(self, budget, cfg, policy, lock, name, env, root=ROOT, scope=()):
        env, problems = npm_config(env)
        problems += budget.check_env(env, policy, cfg["controlled_root"], cfg["env_root"])
        for variable in lock["contained_env"]:
            value = env.get(variable)
            if value and not within(value, cfg["env_root"]):
                problems.append(f"{variable} resolves outside the controlled environment: {Path(value).resolve()}")
        token = env.get("YUKI_V4_LEASE")
        carrying = {k for k, v in env.items() if token and token in v and k != "YUKI_V4_LEASE"}
        needed = sorted(carrying & {"PATH", *policy["required_env"]})
        if needed:
            problems.append(f"{', '.join(needed)} carry the run's K16 lease token, which no child may be given")
        if problems:
            raise Refused(f"the {name} stage's environment leaves the controlled roots: " + "; ".join(problems))
        self.budget, self.cfg, self.name, self.lock = budget, cfg, name, lock
        self.root, self.scope = Path(root), tuple(scope)
        self.lease = lease_places(env)
        self.work = Path(tempfile.mkdtemp(prefix=f"yuki-{name}-", dir=env["TMPDIR"])).resolve()
        self.env = {k: v for k, v in env.items() if k not in lock["stripped_env"] and k not in carrying}
        self.env.update(lock["stage_env"])
        self.env.update(private_env(self.work))
        if "PATH" in self.env:
            # A child could resolve a relative entry against an untrusted working directory.
            self.env["PATH"] = os.pathsep.join(entry for entry in self.env["PATH"].split(os.pathsep)
                                               if os.path.isabs(entry))
        self.home = Path(self.env["HOME"])
        self.verified = {}  # each tool of TOOLS that passed require(), as the argv that runs it
        self.commands, self.reclaimed, self.left_running, self.groups, self.naming = [], False, [], [], []
        self.meter = None  # run_stage's, while the stage runs
        self.places = default_places(self.home, self.env, lock)
        self.before = snapshot({"HOME": self.home})
        self.audited = None
        self.residue_before = untracked(self.root, self.scope)
        self.cache_before = self.cache_bytes()
        self.cache_growth = None

    def cache_bytes(self):
        found = {}
        for name in CACHES:
            top = Path(self.env[name])
            total = self.budget.walk([top]) if top.exists() else {"logical": 0, "allocated": 0, "unreadable": []}
            found[name] = None if total["unreadable"] else max(total["logical"], total["allocated"])
        return found

    def run(self, argv, cwd, timeout=1800, check=True):
        """argv in its own process group, with the place's environment; the group must be empty once it exits.
        Whatever ends the wait, a timeout, Ctrl-C or another exception, the group is ended and seen gone first. The
        record the place keeps, and a failure's, name the run's lease by its public ID, in the command, its working
        folder and its output alike; what this returns is the command's own output. A command named by a tool of
        TOOLS runs the file that tool was verified as, never what PATH finds."""
        command = [str(a) for a in argv]
        if command and command[0] in TOOLS:
            command = [*self.tool(command[0]), *command[1:]]
        carrying = [name for name, value in self.env.items()
                    if any(token and token in value for token, _ in self.lease)]
        if carrying:
            raise Refused("child environment carries the K16 lease token in " + ", ".join(carrying))
        start = time.perf_counter()
        process = subprocess.Popen(command, cwd=cwd, env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.groups.append(process.pid)
        timed_out = False
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # Kept apart from the exit code: a leader that exited 0 while its child held the pipe still timed out.
            timed_out = True
            end_group(process.pid, process, grace=0)
            stdout, stderr = process.communicate()
        except BaseException:
            end_group(process.pid, process)
            self.groups.remove(process.pid)
            raise
        empty = not unconfirmed_alive(process.pid)
        if not empty:
            end_group(process.pid)
        self.groups.remove(process.pid)
        record = {"command": command, "cwd": str(cwd), "exit_code": process.returncode, "timed_out": timed_out,
                  "seconds": round(time.perf_counter() - start, 3), "group_empty": empty,
                  "stdout": stdout[-3000:], "stderr": stderr[-3000:]}
        kept = public(record, self.lease)
        self.commands.append(kept)
        if timed_out or (check and process.returncode) or not empty:
            notes = [f"timed out after {timeout} s"] if timed_out else []
            notes += [] if empty else ["left its group running"]
            raise CommandFailed(dict(kept, stderr="\n".join([kept["stderr"], *notes])) if notes else kept)
        return dict(record, stdout=stdout, stderr=stderr)

    def toolchains(self, need=("python", "uv", "node", "npm")):
        """Each tool the path uses, as the place's PATH finds it: its path, the file it resolves to and that file's
        SHA-256, its version and the version the lock pins, and for uv, Node and npm whether the lock or this host's
        roots approve the very file. They are judged before anything runs them: one not approved never runs, not even
        for --version. An approved one's --version runs by its absolute file, as the stage's other children do, and
        must exit 0. A tool that passes all of it is verified: the place runs it by that file from then on. CPython
        comes last, as uv, once verified, may be asked for it."""
        lock = self.lock
        locked = {"python": lock["python"]["version"], "uv": lock["python"]["uv"], "node": lock["node"]["version"],
                  "npm": lock["node"]["npm"]}
        found = {name: {"locked": locked[name], "path": None, "real": None, "sha256": None, "version": None}
                 for name in need}
        for name, entry in found.items():
            if name != "python" and (path := shutil.which(name, path=self.env.get("PATH"))):
                real = Path(path).resolve()
                entry.update(path=str(path), real=str(real), sha256=sha256(real))
        approve(found, lock, self.cfg)
        for name, entry in found.items():
            if name == "python" or entry["path"] is None or entry.get("approved") is not True:
                continue
            argv = [found["node"]["real"], entry["real"]] if name == "npm" else [entry["real"]]
            done = self.run([*argv, "--version"], self.work, timeout=60, check=False)
            text = (done["stdout"] or done["stderr"]).strip()
            match = re.search(r"(\d+\.\d+\.\d+)", text)
            entry.update(version=match[1] if match else text, probe_exit=done["exit_code"])
            if done["exit_code"] == 0 and entry["version"] == locked[name]:
                self.verified[name] = argv
        if "python" in found:
            entry = found["python"]
            try:
                path = interpreter(lock, self)
            except Refused as refused:
                path, entry["refused"] = None, str(refused)
            if path:
                real = Path(path).resolve()
                entry.update(path=str(path), real=str(real), sha256=sha256(real))
                implementation, release = identity(entry["path"], self)
                entry.update(version=".".join(release.split(".")[:2]) if release else None, release=release,
                             implementation=implementation)
        for name, entry in found.items():
            entry["matches"] = entry["version"] == locked[name] and (
                name != "python" or entry.get("implementation") == lock["python"]["implementation"])
        return found

    def require(self, need):
        """The tools need names, as this place's PATH finds them, refused unless the lock pins and approves them."""
        return require(self.toolchains(need))

    def tool(self, name):
        """The argv that runs name, one of TOOLS: the absolute files it was verified as, verified now if not yet."""
        if name not in self.verified:
            self.require(("node", "npm") if name == "npm" else (name,))
        return self.verified[name]

    def npm_dirs(self, cwd):
        """npm's cache and logs folders as the installed npm resolves them in cwd, from every source of its
        configuration, its environment, npmrc files and its own defaults: Refused unless both lie in the controlled
        environment. npm makes its cache folder as it loads, so an npmrc that moves it outside leaves an empty folder
        there before the refusal; with --logs-max=0 it writes no log."""
        done = self.run(["npm", "config", "list", "--json", "--logs-max=0"], cwd, timeout=120)
        config = json.loads(done["stdout"])
        dirs = {"cache": Path(config["cache"])}
        dirs["logs-dir"] = Path(config.get("logs-dir") or dirs["cache"] / "_logs")
        outside = [f"{key} {path}" for key, path in dirs.items() if not within(path, self.cfg["env_root"])]
        if outside:
            raise Refused(f"npm, as it is configured in {cwd}, would write outside the controlled environment: "
                          + ", ".join(outside))
        return {key: str(path) for key, path in dirs.items()}

    def observe(self, label):
        """One more K16 observation, at a moment the stage knows its output is largest (npm's node_modules, a whole
        environment), since a stage of seconds can fall between the sampler's observations."""
        if self.meter is not None:
            self.meter(mark=label)

    def end_groups(self):
        """Every process group the stage started and has not seen empty, ended and waited out, grandchildren with
        it, each whatever another's end did; each one still running, or not known not to be, is named in
        left_running, with its processes or why they cannot be listed. A group is given up once it is seen gone;
        Refused at the end naming each one that is not."""
        unconfirmed = []
        for pgid in list(self.groups):
            if unconfirmed_alive(pgid):
                try:
                    members = "; ".join(f"{pid} {args}" for pid, group, args in process_table() if group == pgid)
                except Refused as error:
                    members = f"its processes cannot be listed: {error}"
                self.left_running.append(f"process group {pgid}: " + (members or "its processes exited as it was "
                                                                       "listed"))
            try:
                end_group(pgid)
            except Refused as error:
                unconfirmed.append(str(error))
                continue
            self.groups.remove(pgid)
        if unconfirmed:
            raise Refused(f"the {self.name} stage's process groups, each signalled and waited out: "
                          + "; ".join(unconfirmed))

    def reclaim(self):
        """The place removed, its private HOME audited first, once every process group it started is ended and seen
        gone. The processes whose command line names the place are listed, a diagnosis, never ended. Refused when the
        place cannot be removed, or is still there once it was."""
        if self.reclaimed:
            return
        if self.audited is None:
            self.audited = self.audit()
        self.end_groups()
        try:
            self.naming = processes_under(self.work)
        except Refused as error:  # a diagnosis only: the groups the stage started are already seen gone
            self.naming = [f"not listed: {error}"]
        try:
            shutil.rmtree(self.work)
        except OSError as error:
            raise Refused(f"the {self.name} stage's place {self.work} cannot be removed: {error}") from None
        if self.work.exists():
            raise Refused(f"the {self.name} stage's place {self.work} is still there after it was removed")
        self.reclaimed = True
        after = self.cache_bytes()
        self.cache_growth = {name: (after[name] - self.cache_before[name])
                             if None not in (after[name], self.cache_before[name]) else None for name in CACHES}

    def escapes(self):
        """Every file the stage's children wrote in its private HOME, named by the default place it is in: a tool
        that did not use the controlled cache its variable names. Read as the place is reclaimed, or now."""
        return self.audited if self.audited is not None else self.audit()

    def audit(self):
        before, found = self.before["HOME"]["entries"], []
        for rel, value in sorted(snapshot({"HOME": self.home})["HOME"]["entries"].items()):
            path = self.home / rel
            if before.get(rel) == value or (path.is_dir() and not path.is_symlink() and any(path.iterdir())):
                continue
            tool = next((name for name, top in self.places.items() if within(path, top)), None)
            found.append(f"{path} is new in the stage's private HOME" + (f", {tool}'s default place" if tool else ""))
        return found[:50]

    def residue(self):
        return sorted(untracked(self.root, self.scope) - self.residue_before)

    def describe(self):
        return {"name": self.name, "work": str(self.work), "reclaimed": self.reclaimed, "commands": self.commands,
                "left_running": self.left_running, "processes_naming_the_place": self.naming,
                "cache_growth_bytes": self.cache_growth, "cache_before_bytes": self.cache_before,
                "audit": {"private_home": str(self.home), "entries_at_open": len(self.before["HOME"]["entries"]),
                          "controlled_caches": {name: self.env[name] for name in CACHES}}}


# ---------------------------------------------------------------- K16


def formal_place(name, root=ROOT, scope=(), env=None):
    """A Place for a build outside a case, as ci/package.py makes: in the host's K16 build slot this process
    inherited, verified before anything else; yuki-core's K16 tools for this process, this host's roots and policy,
    and this process's environment, under the precheck every stage passes."""
    from case_kit import core, held_slot
    env = dict(os.environ if env is None else env)
    try:
        held_slot(root, "ci/package.py", env)
    except RuntimeError as error:
        raise Refused(str(error)) from None
    tools = core()
    budget = tools.budget
    cfg = budget.host(budget.load_roots(), None, tools.workspace)
    return Place(budget, cfg, budget.load_policy(), load_lock(), name, env, root=root, scope=scope)


def measuring_roots(budget, cfg):
    """What budget.observe_host(cfg) walks, as (label, path): each measured root this side reaches, and each
    registered repository with its linked worktrees, as git lists them. In a container whose slot holder answers
    for the host, as in the Mac's Docker Linux, the repositories are not there: the holder walks them, outside."""
    found = [(f"the measured root {top}", Path(top)) for top in cfg["measured"] if not top.startswith("wsl://")]
    if os.environ.get(budget.OBSERVER) and cfg["name"] == budget.current_host():
        return found
    for name, repo in cfg["repos"].items():
        trees = budget.inventory.worktrees(repo) if (Path(repo) / ".git").exists() else None
        if trees is None:
            raise Refused(f"git cannot read the registered repository {name} at {repo}")
        found.append((f"the registered repository {name}", Path(repo)))
        found += [(f"a linked worktree of the registered repository {name}", Path(w["worktree"])) for w in trees]
    return found


def checkouts(budget, workspace, lock):
    """Each checkout of the three repositories in workspace, with its linked worktrees, as git finds them: where
    their build output lies, whatever a host configuration registers. None where no workspace is known, as in a
    snapshot, whose repository runs from a folder under the controlled root."""
    found = {}
    for name in lock["repositories"].values() if workspace else ():
        main = Path(workspace) / name
        if (main / ".git").exists():
            trees = budget.inventory.worktrees(main)
            if trees is None:
                raise Refused(f"git cannot read the {name} checkout at {main}")
            found[name] = [main, *(Path(w["worktree"]) for w in trees)]
    return found


class Meter:
    """The host's K16 total as yuki-core's budget observes it, with every folder the run writes outside the roots
    that total measures counted in each observation, and the stage's categories walked at the same moments.

    Which root covers each checkout of the three repositories is found from git in the workspace, never from the
    host configuration the total is made from. A checkout no root covers is refused, as is any of own, the run's own
    places, and a host that cannot be measured: nothing is counted as zero."""

    def __init__(self, budget, cfg, workspace, lock, own=(), accounted=()):
        roots = measuring_roots(budget, cfg)

        def covering(path):
            return next((label for label, top in roots if within(path, top)), None)
        self.coverage = {f"the {name} checkout {path}": covering(path)
                         for name, paths in checkouts(budget, workspace, lock).items() for path in paths}
        self.coverage.update({f"this run's {path}": covering(path) for path in own})
        uncovered = [what for what, root in self.coverage.items() if root is None]
        if uncovered:
            raise Refused(f"{', '.join(uncovered)} lies in no root {cfg['name']}'s K16 total measures, so its build "
                          "output would not count in the three repositories' total")
        self.accounted = [Path(p) for p in accounted if covering(p) is None]
        self.coverage.update({f"this run's output {p}": covering(p) or "counted in each observation, outside every "
                              "root the host's total measures" for p in accounted})
        self.budget, self.cfg, self.rows, self.categories = budget, cfg, [], {}

    def watch(self, categories):
        self.categories = categories

    def __call__(self, mark=None):
        """The host's total now, recorded as one row with the categories walked at the same moment and with mark,
        the stage's name for this moment when the stage asked for it: written together, so no other observation can
        come between the row and its mark."""
        try:
            total = self.budget.observe_host(self.cfg)
        except OSError as error:
            raise Refused(f"the host cannot be measured: {error}") from None
        apart = {}
        for path in self.accounted:
            found = self.budget.walk([path]) if os.path.lexists(path) else {"logical": 0, "allocated": 0,
                                                                            "unreadable": []}
            if found["unreadable"]:
                raise Refused(f"{path} cannot be measured: {found['unreadable'][0]}")
            apart[str(path)] = max(found["logical"], found["allocated"])
        total += sum(apart.values())
        row = {"host": total, "outside_measured_roots": apart, "categories": {}}
        if mark:
            row["mark"] = mark
        for name, paths in self.categories.items():
            existing = [p for p in (paths() if callable(paths) else paths) if os.path.lexists(p)]
            found = self.budget.walk(existing)
            if found["unreadable"]:
                raise Refused(f"{name} cannot be measured: {found['unreadable'][0]}")
            row["categories"][name] = max(found["logical"], found["allocated"])
        self.rows.append(row)
        return total


def judge(record, policy, category, escapes=(), residue=(), left_running=(), invalid=()):
    """The stage's one verdict, from every observation of the host, budget.stage's and every row the stage's meter
    recorded, marked or not: it fails on any of them over H, a missing measurement, a record that is not evidence of
    its status, a failed step, an escape, a residue or a process left running; a category over its soft guidance is
    a warning and never a failure."""
    soft = {}
    for name, entry in policy["categories"].items():
        peaks = [row["categories"][name] for row in record.get("categories", []) if name in row["categories"]]
        if peaks:
            soft[name] = {"peak": max(peaks), "guidance": entry["soft_guidance_bytes"],
                          "over": max(peaks) > entry["soft_guidance_bytes"]}
    warnings = [f"{name} peaked at {v['peak']} bytes, over its soft guidance of {v['guidance']}"
                for name, v in soft.items() if v["over"]]
    peak = record.get("peak_observed")
    if peak is not None and peak > policy["warning_bytes"]:
        warnings.append(f"the host peaked at {peak} bytes, over W {policy['warning_bytes']}")
    h = policy["hard_limit_bytes"]
    observed = [o.get("bytes") for o in record.get("observations", [])] + \
        [row.get("host") for row in record.get("categories", [])]
    over = [f"an observation of the host is over H: {v} > {h}" for v in observed if isinstance(v, int) and v > h]
    unmeasured = [] if peak is not None and observed else ["the host was not observed"]
    problems = [*record["problems"], *over, *unmeasured, *(f"the record is not evidence: {p}" for p in invalid),
                *escapes, *residue, *(f"left running: {p}" for p in left_running)]
    return {"status": "fail" if record["status"] != "pass" or problems else "pass", "category": category,
            "soft": soft, "warnings": warnings, "problems": problems}


def run_stage(budget, policy, place, work, meter, category, interval=1.0, planned=None):
    """work(place) as one K16 stage: budget.stage observes the host before, during and after it, every interval
    seconds so a stage of a few seconds is seen while it runs, the place is reclaimed as its cleanup, and the
    record gains the categories walked at each observation, the place's audit and the verdict. With planned, the
    bytes the stage may add at most, budget.precheck first refuses a stage that would take the host over H, and it
    never starts. Returns the record and what work returned, None when it failed or did not start."""
    if planned is not None:
        try:
            checked = budget.precheck(meter.cfg, planned, policy, out=place.work / "precheck.json", measure=meter)
        except budget.Refused as refused:
            place.reclaim()
            record = {"stage": place.name, "status": "fail", "problems": refused.args[0]["problems"],
                      "precheck": refused.args[0], "observations": [], "peak_observed": None,
                      "escapes": [], "residue": [], "categories": [], "place": place.describe()}
            record["verdict"] = judge(record, policy, category)
            return record, None

    def others():
        tmp = Path(place.env["TMPDIR"])
        return [p for p in tmp.iterdir() if p.resolve() != place.work] if tmp.is_dir() else []
    meter.watch({category: [place.work], "shared_cache_and_temp": lambda: [
        *(place.env[name] for name in CACHES), *others()]})
    start, result = len(meter.rows), {}
    place.meter = meter

    def body():
        try:
            result["value"] = work(place)
        except BaseException:
            result["traceback"] = traceback.format_exc()[-4000:]
            raise
        finally:
            place.end_groups()
    began = time.perf_counter()
    try:
        record = budget.stage(place.name, body, meter, policy, cleanup=place.reclaim, interval=interval)
    finally:
        meter.watch({})
        place.meter = None
        if not place.reclaimed:
            place.reclaim()
    record["seconds"] = round(time.perf_counter() - began, 3)
    if planned is not None:
        record["precheck"] = checked
    invalid = budget.validate(record, policy)  # the record as budget.stage made it, from its own observations
    record["categories"] = meter.rows[start:]
    # budget.stage's peak_observed counts the sampler's observations alone; every row the meter recorded while the
    # stage ran, the stage's own marked ones included, observes the same stage. The record publishes the largest of
    # them all, the value judge() holds against H, and keeps the sampler's own beside it.
    record["marks"] = [{"mark": row["mark"], "host": row["host"]} for row in record["categories"] if "mark" in row]
    totals = [record["peak_observed"], *(row["host"] for row in record["categories"])]
    record["sampler_peak_observed"] = record["peak_observed"]
    record["peak_observed"] = max(totals) if None not in totals else None
    record["escapes"], record["residue"] = place.escapes(), place.residue()
    record["place"] = place.describe()
    if "traceback" in result:
        record["traceback"] = result["traceback"]
    record["verdict"] = judge(record, policy, category, record["escapes"], record["residue"], place.left_running,
                              invalid)
    return record, result.get("value")


# ---------------------------------------------------------------- Python


def build_closure(lock, root=ROOT):
    """The build backend's packages, by version and SHA-256, as ci/tooling.lock.json pins them."""
    packages = json.loads((root / lock["python"]["build_closure"]).read_text(encoding="utf-8"))["packages"]
    return {name: {"version": p["version"], "sha256": p["sha256"]} for name, p in packages.items() if name != "uv"}


def normalised(name):
    return name.lower().replace("_", "-").replace(".", "-")


def build_env(directory, place, lock):
    """A build environment holding the hatchling closure alone, installed by hash; its interpreter. Refused when what
    uv lists installed there is not that closure, by name and version: a package more or less is not the lock's."""
    directory = Path(directory)
    directory.parent.mkdir(parents=True, exist_ok=True)
    requirements = directory.parent / f"{directory.name}.requirements.txt"
    requirements.write_text("".join(f"{name}=={p['version']} --hash=sha256:{p['sha256']}\n"
                                    for name, p in sorted(build_closure(lock).items())), encoding="utf-8")
    place.run(["uv", "venv", "--python", interpreter(lock, place), str(directory)], directory.parent)
    place.run(["uv", "pip", "install", "--python", env_python(directory), "--require-hashes", "-r", requirements],
              directory.parent)
    listed = place.run(["uv", "pip", "list", "--python", env_python(directory), "--format", "json"], directory.parent)
    held = {normalised(p["name"]): p["version"] for p in json.loads(listed["stdout"])}
    want = {normalised(name): p["version"] for name, p in build_closure(lock).items()}
    if held != want:
        raise Refused("the build environment is not the closure the lock pins: " + ", ".join(
            f"{name} {held.get(name, 'absent')} (pinned {want.get(name, 'nothing')})"
            for name in sorted(set(held) | set(want)) if held.get(name) != want.get(name)))
    return env_python(directory)


def names_sdk(unit, lock):
    """Whether the unit depends on the plugin SDK, whose wheel must then be the release's."""
    project = tomllib.loads((Path(unit) / "pyproject.toml").read_text(encoding="utf-8")).get("project", {})
    wanted = normalised(lock["sdk"]["python"]["package"])
    return any(normalised(re.split(r"[\s<>=!~;\[@(]", d, maxsplit=1)[0]) == wanted
               for d in project.get("dependencies", []))


def python_wheel(unit, out, place, lock, build_python=None):
    """The unit's wheel and sdist in out, in place: the toolchain checked, the SDK wheel checked against its release
    when the unit depends on it, the lock checked offline, then built from the unit's own sources in the locked build
    environment, which is made in the place when none is given."""
    unit, out = Path(unit), Path(out)
    place.require(("python", "uv"))
    if names_sdk(unit, lock):
        sdk_check(unit, lock)
    if build_python is None:
        build_python = build_env(Path(tempfile.mkdtemp(prefix="build-env-", dir=place.work)), place, lock)
    place.run(["uv", "lock", "--check", "--offline", "--python", interpreter(lock, place)], unit)
    place.run(["uv", "build", "--no-sources", "--no-build-isolation", "--python", build_python, "--out-dir", out],
              unit)
    wheels, sdists = sorted(out.glob("*.whl")), sorted(out.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        raise Refused(f"uv build left {len(wheels)} wheels and {len(sdists)} sdists in its output, not one of each")
    return {"wheel": wheels[0], "sdist": sdists[0]}


def sdk_check(unit, lock, root=ROOT):
    """The SDK wheel the unit's uv source names, against the release that published it: its bytes, and the hash the
    unit's uv.lock records for it, must both be the release's python-sdk asset."""
    unit = Path(unit)
    spec = lock["sdk"]["python"]
    release = json.loads((root / spec["release_lock"]).read_text(encoding="utf-8"))
    pinned = release["assets"][spec["asset"]]["sha256"]
    project = tomllib.loads((unit / "pyproject.toml").read_text(encoding="utf-8"))
    source = project.get("tool", {}).get("uv", {}).get("sources", {}).get(spec["package"], {})
    if "path" not in source:
        raise Refused(f"the unit names no path source for {spec['package']}, so its SDK is not the vendored release")
    wheel = (unit / source["path"]).resolve()
    actual = sha256(wheel) if wheel.is_file() else None
    if actual != pinned:
        raise Refused(f"the SDK wheel {wheel.name} has SHA-256 {actual}, not the {release['tag']} release's {pinned}")
    lock_text = (unit / "uv.lock").read_text(encoding="utf-8")
    entry = next((p for p in tomllib.loads(lock_text)["package"] if p["name"] == spec["package"]), None)
    recorded = [w["hash"].removeprefix("sha256:") for w in (entry or {}).get("wheels", [])]
    if recorded != [pinned]:
        raise Refused(f"uv.lock pins {spec['package']} at {recorded}, not the {release['tag']} release's {pinned}")
    return {"wheel": wheel.name, "sha256": actual, "uv_lock_sha256": recorded[0], "release": release["tag"],
            "release_sha256": pinned}


class Worker:
    def __init__(self, unit, program, module, env_dir, wheel, binding):
        self.unit, self.program, self.module, self.env_dir, self.wheel = unit, program, module, env_dir, wheel
        self.python = env_python(env_dir)
        self.argv = [str(scripts_dir(env_dir) / program)]
        self.binding = binding

    def describe(self):
        return {"program": self.program, "module": self.module, "wheel": self.wheel.name,
                "wheel_sha256": sha256(self.wheel), "argv": self.argv}


def install_env(unit, directory, place, lock, offline):
    """An environment of its own with the unit's locked dependencies, by hash; its interpreter."""
    directory = Path(directory)
    directory.parent.mkdir(parents=True, exist_ok=True)
    requirements = directory.parent / f"{directory.name}.requirements.txt"
    python = interpreter(lock, place)
    place.run(["uv", "venv", "--python", python, str(directory)], directory.parent)
    place.run(["uv", "export", "--frozen", "--no-dev", "--no-emit-project", "--python", python,
               "--output-file", requirements], unit)
    index = ["--no-index"] if offline else []
    place.run(["uv", "pip", "install", "--python", env_python(directory), "--require-hashes", *index, "-r",
               requirements], unit)
    return env_python(directory)


def worker(unit, wheel, directory, place, lock):
    """The unit's worker installed in an environment of its own: plugin.toml's program must be a console script of
    the unit's pyproject.toml whose module the unit's own wheel holds. Its dependencies come by hash from uv.lock,
    with no index, so the SDK can only be the vendored release wheel, which is checked against its release before
    anything installs: a mismatch stops the stage there."""
    unit, wheel = Path(unit), Path(wheel)
    plugin = tomllib.loads((unit / "plugin.toml").read_text(encoding="utf-8"))
    program = plugin.get("program")
    scripts = tomllib.loads((unit / "pyproject.toml").read_text(encoding="utf-8")).get("project", {}).get(
        "scripts", {})
    if not program or program not in scripts:
        raise Refused(f"plugin.toml's program {program!r} is no console script of the unit, so the unit's wheel "
                      "starts no worker")
    module = scripts[program].partition(":")[0]
    names = set(zipfile.ZipFile(wheel).namelist())
    path = module.replace(".", "/")
    if f"{path}.py" not in names and f"{path}/__init__.py" not in names:
        raise Refused(f"the console script {program} runs {module}, which the unit's own wheel {wheel.name} does not "
                      "hold: the worker would be another package's, or none")
    sdk_check(unit, lock)  # the release's digest, before anything is installed
    python = install_env(unit, directory, place, lock, offline=True)
    place.run(["uv", "pip", "install", "--python", python, "--no-deps", "--no-index", wheel], unit)
    binding = {"namespace": f"{plugin['id']}.plugin", "manifest_revision": f"{plugin['id']}-r1",
               "grants": list(plugin.get("grants", [])), "declarations": []}
    return Worker(unit, program, module, Path(directory), wheel, binding)


def install_check(unit, wheel, directory, place, lock, smoke):
    """The unit's wheel installed alone, with its locked dependencies by hash, and started: smoke's result."""
    python = install_env(unit, directory, place, lock, offline=False)
    place.run(["uv", "pip", "install", "--python", python, "--no-deps", "--no-index", wheel], unit)
    done = place.run([python, "-I", *smoke], Path(directory).parent, check=False)
    return {"exit_code": done["exit_code"], "stdout": done["stdout"][-2000:], "stderr": done["stderr"][-2000:],
            "wheel": Path(wheel).name}


def executable(pid):
    """The file a running process executes."""
    if sys.platform == "darwin":
        import ctypes
        buffer = ctypes.create_string_buffer(4096)
        size = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath(pid, buffer, ctypes.sizeof(buffer))
        if size <= 0:
            raise Refused(f"the executable of process {pid} cannot be read")
        return buffer.value.decode()
    return os.readlink(f"/proc/{pid}/exe")


def reference_executable(python, place):
    """What a process of the run environment's interpreter, one of place's children, executes, as executable() reads
    it."""
    process = subprocess.Popen([str(python), "-I", "-c", "import sys; sys.stdin.read()"], cwd=place.work,
                               env=place.env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, start_new_session=True)
    place.groups.append(process.pid)
    try:
        return executable(process.pid)
    finally:
        process.stdin.close()
        end_group(process.pid, process, grace=0)
        place.groups.remove(process.pid)


def verify_stdio(worker, place, cwd, binding=None):
    """The worker against the published SDK's own peer over stdio, both place's children: both initiate and agree,
    each answers every deny fault with its code, the worker's process is the run environment's CPython, and a restart
    works both ways. A side that leaves a process running in its group once it exits is refused."""
    from handshake_wire import crosswire
    binding = binding or worker.binding
    cwd = Path(cwd)
    binding_file = cwd / f"binding-{uuid.uuid4().hex[:8]}.json"
    binding_file.write_text(json.dumps(binding), encoding="utf-8")
    contract = json.loads(place.run(
        [worker.python, "-I", "-c", "import json; from yuki_plugin_sdk.generated import CONTRACT; "
         "print(json.dumps(CONTRACT))"], cwd, timeout=60)["stdout"])
    index = {"schema_revision": contract["schema_revision"], "methods": contract["methods"]}
    errors = contract["errors"]
    consumer = [*worker.argv, str(binding_file)]
    host = [str(worker.python), "-I", "-m", "yuki_plugin_sdk.peer", "--binding", str(binding_file), "--initiate"]
    expected = reference_executable(worker.python, place)
    identity = json.loads(place.run(
        [worker.python, "-I", "-c", "import json, platform, sys; print(json.dumps({'implementation': "
         "sys.implementation.name, 'version': platform.python_version()}))"], cwd, timeout=60)["stdout"])
    seen = []

    def inspect(start):
        """Checks the worker's process at each start, the first and every one after a restart."""
        def check(pids):
            actual = executable(pids["consumer"])
            same = os.path.exists(actual) and os.path.samefile(actual, expected)
            seen.append({"start": start, "actual": actual, "same_as_run_env": same})
            if not same:
                raise Refused(f"the worker's process at its {start} start runs {actual}, not the run environment's "
                              f"CPython {identity['version']} ({expected})")
        return check

    def wire(start):
        try:
            return asyncio.run(asyncio.wait_for(crosswire(consumer, host, cwd, binding, index, errors, place.env,
                                                          optional=[], inspect=inspect(start),
                                                          started=place.groups), timeout=60))
        except Refused:
            raise
        except Exception as error:  # what the wire saw is the refusal
            raise Refused(f"{type(error).__name__}: {error}") from None
    first = wire("first")
    agreed = first["consumer_receipt"]["accepted"]
    deny = {}
    for side, label in (("consumer", "worker"), ("producer_peer", "host")):
        deny[label] = {}
        for reason, response in first["faults"][side].items():
            if reason == "optional_fields":
                deny[label][reason] = {"code": "agreed" if response.get("result") == agreed else response,
                                       "expected": "agreed"}
            else:
                deny[label][reason] = {"code": response.get("error", {}).get("code"), "expected": errors[reason]}
    restart = {}
    for label, killed in (("worker_killed", "consumer"), ("host_killed", "producer_peer")):
        try:
            outcome = asyncio.run(asyncio.wait_for(interrupted(consumer, host, cwd, place, killed,
                                                               inspect(f"{label} restart's interrupted")), timeout=60))
        except Refused:
            raise
        except Exception as error:  # what the interrupted pair saw is the refusal
            raise Refused(f"{type(error).__name__}: {error}") from None
        again = wire(f"{label} restart's fresh")
        outcome["fresh_agreement_same"] = again["consumer_receipt"]["accepted"] == agreed
        restart[label] = outcome
    lines = [t["line"] for t in first["transcript"] if t.get("from") == "consumer"]
    hosts = [t["line"] for t in first["transcript"] if t.get("from") == "producer_peer"]
    return {"executable": {**identity, "path": seen[0]["actual"], "expected": expected, "starts": seen,
                           "same_as_run_env": len(seen) == 5 and all(s["same_as_run_env"] for s in seen)},
            "normal": {"agreed": True, "receipt_matches": first["consumer_receipt"] == {"id": 1, "accepted": agreed},
                       "worker_request": lines[0], "host_request": hosts[0], "agreement": agreed},
            "deny": deny, "restart": restart, "binding": binding}


async def interrupted(consumer, host, cwd, place, killed, inspect):
    """Both sides start, place's children, and send their requests, each gets the other's, and one side dies before
    the other's request is answered: the survivor must exit non-zero, saying a request is pending, once its stdin
    closes. inspect gets each side's process ID once both have sent their request."""
    from handshake_wire import end_all, exited, left_running, start
    processes, stderr = {}, {}
    try:
        for label, command in (("consumer", consumer), ("producer_peer", host)):
            processes[label], stderr[label] = await start(command, cwd, place.env, place.groups)
        requests = {label: await p.stdout.readline() for label, p in processes.items()}
        inspect({label: process.pid for label, process in processes.items()})
        for label, other in (("consumer", "producer_peer"), ("producer_peer", "consumer")):
            processes[other].stdin.write(requests[label])
            await processes[other].stdin.drain()
        # The host answers the worker's request; that answer is never delivered.
        await processes["producer_peer"].stdout.readline()
        await processes["consumer"].stdout.readline()
        processes[killed].kill()
        await exited(processes[killed])
        alive = "producer_peer" if killed == "consumer" else "consumer"
        processes[alive].stdin.close()
        code = await asyncio.wait_for(exited(processes[alive]), timeout=20)
        if left := await left_running(processes):
            raise RuntimeError(f"{' and '.join(left)} left a process running in its process group once it exited")
        text = await stderr[alive].text()
        return {"killed": "worker" if killed == "consumer" else "host", "survivor_exit": code,
                "pending_reported": "pending" in text.lower(), "survivor_stderr": text.strip()[-400:]}
    finally:
        await end_all(processes.values(), stderr.values(), place.groups)


# ---------------------------------------------------------------- static web


def static_sources(unit, lock):
    """The front end's source files the dist is built from, by path relative to the unit, with their SHA-256."""
    unit, found = Path(unit), {}
    for entry in lock["static"]["sources"]:
        path = unit / entry
        if path.is_file():
            found[entry] = sha256(path)
        elif path.is_dir():
            for file in sorted(p for p in path.rglob("*") if p.is_file() and not p.name.startswith("._")):
                found[file.relative_to(unit).as_posix()] = sha256(file)
        else:
            raise Refused(f"the front end's source {entry} is missing")
    return found


def dist_files(dist):
    return {p.relative_to(dist).as_posix(): sha256(p) for p in sorted(Path(dist).rglob("*"))
            if p.is_file() and p.name != STAMP}


def leftovers(*tops):
    """Installed dependencies or package caches under tops, outermost first."""
    found = []
    for top in map(Path, tops):
        for folder, dirs, files in os.walk(top):
            for item in [d for d in dirs if d in DEPENDENCIES]:
                found.append(str((Path(folder) / item).relative_to(top)))
                dirs.remove(item)
            if "pyvenv.cfg" in files:
                found.append(str((Path(folder) / "pyvenv.cfg").relative_to(top)))
    return sorted(found)


def package(package_root, name, items):
    """items, by the name each keeps, copied into package_root/name, the final packages; then the whole package root
    scanned, so nothing installed or cached sits beside what is kept. Refused, naming what it found."""
    target = Path(package_root) / name
    target.mkdir(parents=True, exist_ok=True)
    for kept, source in items.items():
        if Path(source).is_dir():
            shutil.copytree(source, target / kept)
        else:
            shutil.copy2(source, target / kept)
    left = leftovers(package_root)
    if left:
        raise Refused(f"the final package root {package_root} holds dependencies or caches: " + ", ".join(left))
    return target


def static_dist(unit, out, place, lock):
    """The front end's dist in out: npm installs its lock into a copy of its sources in the place, the build writes
    dist there, the dist is stamped with the sources and the toolchain, and the copy, node_modules with it, is
    removed. Refused when the toolchain is not the lock's or anything of the install is left."""
    tools = place.require(("node", "npm"))
    sources = static_sources(unit, lock)
    copy = place.work / "source"
    for relative in sources:
        (copy / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(Path(unit) / relative, copy / relative)
    tools["npm"]["dirs"] = place.npm_dirs(copy)
    place.run(["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"], copy)
    place.observe("node_modules installed")
    modules = copy / "node_modules"
    total = place.budget.walk([modules])
    typescript = json.loads((modules / "typescript/package.json").read_text(encoding="utf-8"))["version"]
    place.run(["npm", "run", "build"], copy)
    place.observe("dist built")
    dist = copy / lock["static"]["dist"]
    stamp = {"unit": lock["static"]["unit"], "sources": sources, "files": dist_files(dist),
             "source_sha256": hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest(),
             "toolchain": {"node": tools["node"]["version"], "npm": tools["npm"]["version"],
                           "typescript": typescript}}
    (dist / STAMP).write_text(json.dumps(stamp, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(dist), str(out))
    shutil.rmtree(copy)
    left = leftovers(place.work)
    if left:
        raise Refused("packaging left dependencies behind: " + ", ".join(left))
    return {"dist": out, "files": stamp["files"], "node_modules_bytes": max(total["logical"], total["allocated"]),
            "left": left, "toolchain": stamp["toolchain"], "source_sha256": stamp["source_sha256"]}


def verify_dist(dist, unit, lock):
    """A dist's stamp, when the dist is what its stamp says and its sources are still the unit's; Refused when the
    dist has no stamp, changed after it, or is older than its source."""
    dist = Path(dist)
    if not (dist / STAMP).is_file():
        raise Refused(f"the dist has no {STAMP}: the source it was built from cannot be shown")
    stamp = json.loads((dist / STAMP).read_text(encoding="utf-8"))
    files = dist_files(dist)
    if files != stamp["files"]:
        changed = sorted(set(files) ^ set(stamp["files"]) | {k for k in files if stamp["files"].get(k) != files[k]})
        raise Refused("the dist changed after its stamp was written: " + ", ".join(changed))
    sources = static_sources(unit, lock)
    if sources != stamp["sources"]:
        changed = sorted(set(sources) ^ set(stamp["sources"]) |
                         {k for k in sources if stamp["sources"].get(k) != sources[k]})
        raise Refused("the dist is stale: its source changed since it was built: " + ", ".join(changed))
    return stamp


# ---------------------------------------------------------------- server runtimes


SKIP = {".git", "node_modules", "target", "dist", ".venv", "__pycache__"}


def manifests(root, name):
    for folder, dirs, files in os.walk(root):
        rel = Path(folder).relative_to(root)
        dirs[:] = [d for d in dirs if d not in SKIP and not d.startswith("._") and
                   not (rel == Path(".") and d in ("artifacts", "releases"))]
        if name in files:
            yield Path(folder) / name


def server_runtimes(root, lock):
    """Every plugin program and Python entry point by the runtime it runs on, every package.json, the catalog's
    ecosystems and any Node base image: a server runtime other than Rust 1.96.0 and CPython 3.12 is a problem."""
    root = Path(root)
    entries, problems = [], []
    rust = lock["rust"]["version"]
    for manifest in sorted(manifests(root, "plugin.toml")):
        folder, rel = manifest.parent, manifest.parent.relative_to(root).as_posix()
        plugin = tomllib.loads(manifest.read_text(encoding="utf-8"))
        program, entry = plugin.get("program"), {"path": rel, "program": plugin.get("program")}
        if (folder / "package.json").exists():
            problems.append(f"{rel}: a plugin folder holds a Node package")
        if program and (folder / "Cargo.toml").is_file():
            cargo = tomllib.loads((folder / "Cargo.toml").read_text(encoding="utf-8"))
            names = [b["name"] for b in cargo.get("bin", [])] or [cargo.get("package", {}).get("name")]
            toolchain = folder / "rust-toolchain.toml"
            channel = tomllib.loads(toolchain.read_text(encoding="utf-8")).get("toolchain", {}).get("channel") \
                if toolchain.is_file() else None
            entry.update(runtime="rust", toolchain=channel)
            if program not in names or channel != rust:
                problems.append(f"{rel}: program {program} is not a Rust {rust} binary of its crate "
                                f"({names}, {channel})")
        elif program and (folder / "pyproject.toml").is_file():
            project = tomllib.loads((folder / "pyproject.toml").read_text(encoding="utf-8")).get("project", {})
            spec = project.get("requires-python", "")
            entry.update(runtime="cpython", requires_python=spec)
            if program not in project.get("scripts", {}) or not re.search(r"(>=|==|~=)\s*3\.12\b", spec):
                problems.append(f"{rel}: program {program} is not a CPython 3.12 console script ({spec!r})")
        elif not program and plugin.get("entrypoint"):
            module = plugin["entrypoint"].partition(":")[0].replace(".", "/")
            entry.update(runtime="cpython-in-process")
            if not ((folder / f"{module}.py").is_file() or (folder / module / "__init__.py").is_file()):
                problems.append(f"{rel}: entry point {plugin['entrypoint']} is no Python module of the plugin")
        else:
            entry.update(runtime=None)
            problems.append(f"{rel}: program {program!r} runs on neither Rust {rust} nor CPython 3.12")
        entries.append(entry)
    allowed_unit = lock["static"]["unit"]
    packages = []
    for manifest in sorted(manifests(root, "package.json")):
        rel = manifest.relative_to(root).as_posix()
        data = json.loads(manifest.read_text(encoding="utf-8"))
        allowed = (rel == f"{allowed_unit}/package.json" and data.get("private") is True and
                   set(data.get("scripts", {})) == {"build"} and not data.get("dependencies") and
                   set(data.get("devDependencies", {})) <= {"typescript"} and
                   not {"main", "bin", "exports", "module", "browser"} & set(data))
        packages.append({"path": rel, "allowed": allowed, "scripts": sorted(data.get("scripts", {})),
                         "dependencies": sorted(data.get("dependencies", {})),
                         "devDependencies": sorted(data.get("devDependencies", {}))})
        if not allowed:
            problems.append(f"{rel}: a package.json other than the static front end's build")
    ecosystems = {}
    for manifest in sorted((root / "catalog").glob("*.json")) if (root / "catalog").is_dir() else []:
        if manifest.name == "verified.json" or manifest.name.startswith("._"):
            continue
        unit = json.loads(manifest.read_text(encoding="utf-8"))
        ecosystems.setdefault(unit.get("ecosystem"), []).append(unit.get("unit_id"))
    images = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP and not (Path(folder) == root and d in ("artifacts",))]
        for name in files:
            if name.startswith("Dockerfile") or name.startswith("Containerfile"):
                text = (Path(folder) / name).read_text(encoding="utf-8", errors="replace")
                for line in text.splitlines():
                    if re.match(r"\s*(FROM|ARG)\b", line, re.I) and re.search(r"(^|[\s=/])(node|nodejs)[:@]", line):
                        images.append(f"{(Path(folder) / name).relative_to(root).as_posix()}: {line.strip()}")
    problems += [f"a Node base image: {line}" for line in images]
    return {"programs": entries, "package_json": packages, "ecosystems": ecosystems, "node_images": images,
            "problems": problems}
