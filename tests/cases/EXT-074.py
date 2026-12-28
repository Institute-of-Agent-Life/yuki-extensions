"""EXT-074: Code (the Monty VM, plugins/codemode) and Tavily leave for good, and what they left stays readable.

K00 first, each fail condition a check: a fresh install pulls neither Monty nor Tavily and declares none of their
tools or capabilities; an old VM operation of unknown outcome imports with no script run and no child effect; a
forgotten historical result does not come back through a retired reader. Then the history: the old receipts and
the taskbook text byte for byte as the base kept them, yuki-core's registry and this repository's progress record
retiring the four cards, and no retained file still starting, building or reading what was removed. Every check runs
and the run fails at the end with each one that failed, so a red run names every failing condition.

A fresh install is judged by what its files declare once parsed: catalog units, plugin manifests, Compose services
and lock entries. A scan for the retired names runs beside it as a diagnostic that fails nothing. The kept reader
must report what the original Host recorded: children only from the Host's receipts; attempts, created children,
ACKs sent and ACKs accepted apart; no forgotten operation read back while its sources were read in part, nor
once the Host erased one of its children; every manifest member accounted for; and a malformed journal named,
without stopping the others.

The run builds nothing and starts no VM, Code script, network peer or Tavily call. Old Code receipts are read as
bytes: from the working tree, from HEAD in a sparse checkout, or from the runner's snapshot. The kept reader imports
them, and the same run folders written out again, in a child Python whose audit hook records every process, socket,
compile, exec, import and write. The forgotten result is a synthetic record in the original wire format; no VM made
it."""

import ast
import base64
import hashlib
import importlib.util
import json
import re
import runpy
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ci/v4"))
from case_kit import Checks, blob, core, write  # noqa: E402

CARD = "EXT-074"
K00 = {
    "fresh-install": "a fresh install pulls neither Monty nor Tavily, and declares none of their tools or capabilities",
    "unknown-import": "an old VM operation of unknown outcome imports with zero scripts run and zero child effects",
    "forgotten-result": "a forgotten historical result does not come back through a retired reader",
}
# Code and Tavily as an install's parsed files would carry them: the units and the plugin namespace old Hosts knew
# the worker by (code_a), the programs, the tools the model saw, the grants and the composition and search methods,
# the Code worker's and Tavily's environment, the packages, and the names of their images. code_direct, the inert
# tool field yuki-core keeps for install revision stability and never reads, is none of them.
RETIRED_UNITS = ("codemode", "monty-runtime")
RETIRED_IDS = {"codemode", "monty-runtime", "code_a"}
RETIRED_PROGRAMS = {"yuki-codemode", "monty", "monty-isolated"}
RETIRED_TOOLS = {"execute_code", "lookup_tools", "tavily_search", "code_a"}
RETIRED_GRANTS = {"composition.read", "composition.execute", "search.external"}
RETIRED_METHODS = {"tool.catalog", "tool.schema", "tool.invoke", "tool.resume", "code.sources", "code.snapshot.put",
                   "code.snapshot.get", "code.resume", "search.begin", "search.finish", "search.status"}
RETIRED_ENV = re.compile(r"(YUKI_CODE_|TAVILY)", re.IGNORECASE)
RETIRED_NAME = re.compile(r"monty|codemode|tavily", re.IGNORECASE)
RETIRED_PACKAGES = {"yuki-codemode", "monty", "pydantic-monty", "pydantic-monty-client", "tavily-python"}
# The diagnostic scan: the same names as plain text. A comment that says "No Monty required" hits it, so it fails
# nothing; the parsed declarations above are the check.
TERMS = ("codemode", "monty", "tavily", "execute_code", "lookup_tools", "composition.read", "composition.execute",
         "code.snapshot", "code.sources", "code.resume", "tool.invoke", "tool.resume", "yuki_code_", "code_tool",
         "code_projection", "search.external", "search.begin")
# What a fresh install reads or pulls besides each release unit's own folder.
SURFACES = ("catalog/", "deploy/", ".github/workflows/", "releases/", "tools/yuki-setup/inputs/")
SURFACE_FILES = ("Cargo.toml", "Cargo.lock")
# The Monty image's identities as the history recorded them, by file and field.
IMAGE_RECORDS = {"image-id.txt": None, "image-inspect.json": "Id", "image-digests.json": ("oci_manifest", "config"),
                 "oci-manifest.json": "config", "native-feed-ack.json": "image"}
# The one reader kept for the Code receipts, and where any other reader of them would live.
READER = "ci/legacy_code.py"
CODE_PLACES = ("ci/", "tests/peers/", "plugins/", "tools/", "images/", "connector/", "examples/", "templates/")
CODE_SUFFIXES = (".py", ".rs", ".ts", ".js", ".sh", ".ps1")
RECEIPT_METHODS = ("code.snapshot.put", "code.snapshot.get", "tool.invoke", "code.resume")
# The old runs whose child outcome stayed unknown.
UNKNOWN = ("artifacts/EXT-024/candidate-03/unknown", "artifacts/EXT-024/case-unknown-01")
# The real runs whose Host refused a child or its ACK, and the code its refusal carried: "method, grant or original
# scope denied" (docs/core-interface-requests.md).
REFUSED = {"refusal": "artifacts/EXT-024/refusal-01/code", "control": "artifacts/EXT-024/control-01/code-control",
           "ack": "artifacts/EXT-023/core034-consumer-01"}
HOST_DENIED = -32003
# The real runs whose dated receipts the reader must project: a run's paid attempts at its first cut, and the
# deliveries a consumer recorded at its ACK refusal; and the run recovered twice.
CUT = "artifacts/EXT-024/case-before-feed-02"
RECOVERED = "artifacts/EXT-024/case-after-feed-twice-01"
# The real run whose tool.catalog request is given a malformed handle: the worker asks the Host for its tool catalog
# at line 6, an RPC whose answer names no operation.
CATALOG = "artifacts/EXT-024/candidate-03/after-feed-twice"
CHILD = ("ordinal", "attempts", "operation", "state", "ack_sent", "ack_accepted", "refusals")
# The history, as the base f6e0a1e kept it: every Code receipt, the EXT-029 replacement evidence, the readiness
# records of both, and the v3.2 taskbook text.
HISTORY = ("artifacts/EXT-023/", "artifacts/EXT-024/", "artifacts/EXT-001/codemode-packaging-01/", "artifacts/EXT-029/",
           "docs/taskbook/v3.2/")
HISTORY_FILES = tuple("artifacts/readiness/" + name for name in (
    "after-core015-refusal-intake.json", "after-core034-feed-recovery.json", "after-core034-readiness.json",
    "after-model-native-search.json", "after-native134-diagnostics.json", "after-ssh-wsl-readiness.json",
    "codemode-ssh-wsl-preflight.py", "codemode-windows-preflight.py", "core034-handoff-inspection.json",
    "core034-ssh-wsl-prerequisites.json", "core034-windows-prerequisites.json"))
HISTORY_COUNT = 358
HISTORY_SHA256 = "ed4697a18d02256977bcf978f241aed03e0bc3824c9c7c2fbd857033e813886d"
# Where a removed path may still be named: the history, the records of other cards' runs, and this case.
RECORDS = ("artifacts/", "docs/", "ci/v4/cleanup-plan.json", "compat/core-015-isolation/", "tests/cases/EXT-074.py")
# What leaves, what it pulled or declared, and who started, built or read it.
REMOVED = {
    "plugins/codemode": {
        "what": "the Rust Code worker yuki-codemode 0.1.0-alpha.1: tool.call, code.resume and forget.request, the "
                "composition client, and the launcher of the Monty worker",
        "pulled": ["yuki-plugin-sdk =1.0.0-alpha.5 from compat/core-034", "serde_json =1.0.145", "sha2 =0.10.9",
                   "base64 =0.22.1", "tempfile =3.23.0"],
        "declared": ["grants tool.call, composition.read, composition.execute, forget.owner",
                     "env YUKI_CODE_RUNTIME_CONFIG", "program yuki-codemode"],
        "consumers": ["catalog/codemode.json", "Cargo.toml (workspace exclude)", "catalog/monty-runtime.json",
                      "ci/codemode_worker_check.py", "tests/peers/codemode_owner.py"]},
    "images/monty-runtime": {
        "what": "the Monty VM image (OCI, linux/amd64): Monty 3f9d6ef from pydantic/monty with a vendored patch, the "
                "yuki_monty_backend bridge, the launcher, and the AppArmor and seccomp profiles its Compose overlay "
                "started the code container with (YUKI_CODE_IMAGE)",
        "pulled": ["docker.io/library/python:3.12-slim", "docker.io/library/rust:1.96.0-slim",
                   "ghcr.io/astral-sh/uv:0.11.31", "github.com/pydantic/monty@3f9d6ef413fb",
                   "Yuki baseline 329ca7c487414d2f54ddd98ff4727446ed2446cd"],
        "declared": ["release unit monty-runtime/v0.1.0-alpha.1"],
        "consumers": ["catalog/monty-runtime.json", "ci/monty_linux_check.py", "tests/unit/test_oci_package.py",
                      ".github/workflows/plugin.yml (job monty-runtime, package steps)"]},
    "catalog/codemode.json": {
        "what": "the codemode release unit", "pulled": [], "declared": ["release unit codemode/v0.1.0-alpha.1"],
        "consumers": ["ci/units.py load_catalog: ci/package.py, ci/affected.py and the plugin.yml package matrix",
                      "ci/v4/language_runner.py server_runtimes (EXT-073)"]},
    "catalog/monty-runtime.json": {
        "what": "the monty-runtime release unit", "pulled": [], "declared": ["release unit monty-runtime"],
        "consumers": ["ci/units.py load_catalog: ci/package.py, ci/affected.py and the plugin.yml jobs",
                      "ci/v4/language_runner.py server_runtimes (EXT-073)"]},
    "compat/core-034": {
        "what": "the unpublished CORE-034 SDK 1.0.0-alpha.5 crate, its Host preview and the composition method "
                "contract: the Code worker's SDK and nobody else's",
        "pulled": ["yuki-plugin-sdk-1.0.0-alpha.5.crate"], "declared": ["composition methods revision 1"],
        "consumers": ["catalog/codemode.json (sdk_contract)", "ci/codemode_worker_check.py"]},
    "ci/codemode_worker_check.py": {
        "what": "the CI build and test of the Code worker", "pulled": ["cargo build of plugins/codemode"],
        "declared": [], "consumers": [".github/workflows/plugin.yml (job codemode-worker)"]},
    "ci/monty_linux_check.py": {
        "what": "the CI docker build and isolated run of the Monty image", "pulled": ["docker build"],
        "declared": [], "consumers": [".github/workflows/plugin.yml (job monty-runtime)",
                                      "tests/unit/test_monty_ci_evidence.py"]},
    "ci/codemode_rejection_intake.py": {
        "what": "the HJW driver that ran EXT-024's refusal cases through a real Code worker", "pulled": [],
        "declared": [], "consumers": ["docs/EXT-024-rejection-sequences.md (its reproduction, kept as history)"]},
    "ci/codemode_rejection_verify.py": {
        "what": "the HJW verifier that re-read the refusal transcripts, whole frames included", "pulled": [],
        "declared": [], "consumers": ["docs/EXT-024-rejection-sequences.md (its reproduction, kept as history)"]},
    "tests/cases/EXT-023.py": {
        "what": "the retired card's case: it starts the VM through the harness", "pulled": [], "declared": [],
        "consumers": ["catalog/codemode.json (check_paths)"]},
    "tests/cases/EXT-024.py": {
        "what": "the retired card's case: it replays the old operations through the VM", "pulled": [],
        "declared": [], "consumers": ["catalog/codemode.json (check_paths)"]},
    "tests/peers/codemode_cases.py": {
        "what": "the harness the two cases share", "pulled": [], "declared": [],
        "consumers": ["tests/cases/EXT-023.py", "tests/cases/EXT-024.py", "catalog/codemode.json"]},
    "tests/peers/codemode_owner.py": {
        "what": "the HJW owner that wrote a host config granting composition and started the worker",
        "pulled": [], "declared": ["grants composition.read, composition.execute", "code_tool"],
        "consumers": ["tests/peers/codemode_cases.py", "catalog/codemode.json"]},
    "tests/peers/codemode_wsl.py": {
        "what": "the WSL transport that ran the worker in Arch", "pulled": [], "declared": [],
        "consumers": ["tests/peers/codemode_owner.py", "catalog/codemode.json"]},
    "tests/peers/codemode_evidence.py": {
        "what": "the retired reader: it decoded every snapshot and returned child arguments and native calls",
        "pulled": [], "declared": [], "consumers": ["tests/peers/codemode_cases.py", "catalog/codemode.json"]},
    "tests/unit/test_monty_ci_evidence.py": {
        "what": "the unit test of the Monty CI evidence", "pulled": [], "declared": [],
        "consumers": [".github/workflows/plugin.yml (package step)"]},
}
# The run that forgets: a synthetic Code run in the original wire format, its child result later forgotten.
CANARY = "EXT-074 forgotten child result 6f1d93"
FORGOTTEN = {"parent": "7a4f0d52-0e74-4d1c-9a51-000000000074", "child": "7a4f0d52-0e74-4d1c-9a51-000000000075",
             "handle": "7a4f0d52-0e74-4d1c-9a51-000000000076", "execution": "7a4f0d52-0e74-4d1c-9a51-000000000077"}
# The child Python the reader runs in, without bytecode: the audit hook is installed after its imports and before
# any record is read, through read_case() from bytes and through read_folder() from the run folders on disk.
DRIVER = r'''
import base64, json, os, sys
sys.path.insert(0, sys.argv[1])
import legacy_code
items = json.loads(sys.stdin.buffer.read())
cases = {name: ({k: base64.b64decode(v) for k, v in item["files"].items()}, item["manifest"])
         for name, item in items["cases"].items()}
WATCH = {"compile", "exec", "import", "os.system", "os.fork", "os.forkpty", "os.startfile", "pty.spawn",
         "ctypes.dlopen", "marshal.loads", "code.__new__", "urllib.Request", "http.client.connect", "os.remove",
         "os.rename", "os.mkdir", "os.rmdir", "os.truncate", "shutil.rmtree", "shutil.copyfile", "shutil.move"}
PREFIXES = ("subprocess.", "os.exec", "os.spawn", "os.posix_spawn", "socket.", "webbrowser.")
WRITE = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
seen, violations = {}, []
def hook(event, args):
    seen[event] = seen.get(event, 0) + 1
    if event in WATCH or event.startswith(PREFIXES):
        violations.append([event, repr(args)[:300]])
    elif event == "open":
        mode, flags = args[1], args[2]
        if (isinstance(mode, str) and any(c in mode for c in "wax+")) or (isinstance(flags, int) and flags & WRITE):
            violations.append([event, repr(args)[:300]])
sys.addaudithook(hook)
reports = {name: legacy_code.read_case(files, manifest) for name, (files, manifest) in cases.items()}
folders = {name: legacy_code.read_folder(path) for name, path in items["folders"].items()}
sys._getframe()  # the probe: an event the hook must see, so its silence above means something
sys.stdout.write(json.dumps({"reports": reports, "folders": folders, "violations": violations, "events": seen}))
'''


def listing(root):
    """The repository's files as the run sees them: the runner's snapshot record, else git's tracked and untracked
    files that are not ignored, the sparse checkout's left-out ones included."""
    record = root / ".yuki-source.json"
    if record.is_file():
        return sorted(json.loads(record.read_bytes())["files"])
    found = subprocess.run(["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                           capture_output=True, check=True)
    return sorted(set(found.stdout.decode("utf-8").split("\0")) - {""})


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def text(root, name, limit=4 << 20):
    """A checked-out file's text, lowercased; None for one left out, too large, or binary."""
    path = root / name
    if not path.is_file() or path.stat().st_size > limit:
        return None
    data = path.read_bytes()
    return None if b"\0" in data[:8192] else data.decode("utf-8", errors="replace").lower()


def hits(root, names, terms):
    found = []
    for name in names:
        body = text(root, name)
        if body is not None:
            found += [[name, term] for term in terms if term.lower() in body]
    return found


def catalog(root):
    sys.path.insert(0, str(root / "ci"))
    from units import load_catalog
    return load_catalog(root)


# ---------------------------------------------------------------- Compose files, as `docker compose config` reads them

def uncomment(line):
    """line without its comment: a # at its start or after a blank, outside a quoted scalar."""
    quote = None
    for at, char in enumerate(line):
        if quote:
            quote = None if char == quote else quote
        elif char in "'\"" and (at == 0 or line[at - 1] in " \t[,{"):
            quote = char
        elif char == "#" and (at == 0 or line[at - 1] in " \t"):
            return line[:at]
    return line


KEY = re.compile(r"""(?:'([^']*)'|"([^"]*)"|([^\s'"#\[\]{},:-][^#]*?|-[^\s#][^#]*?))\s*:(?:\s+|$)""")


def split_key(line):
    """(key, rest) of a block mapping line "key: rest", or None for a line that is none."""
    match = KEY.match(line)
    if not match:
        return None
    return next(group for group in match.groups() if group is not None), line[match.end():].strip()


def flow_items(inner):
    items, quote, start = [], None, 0
    for at, char in enumerate(inner):
        if quote:
            quote = None if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char in "[{":
            raise ValueError("a nested flow collection is not read here")
        elif char == ",":
            items.append(inner[start:at])
            start = at + 1
    items.append(inner[start:])
    return [item.strip() for item in items if item.strip()]


def scalar(value):
    """A plain or quoted scalar, or a one-line flow sequence of them."""
    if value[:1] in ("&", "*", "!", "{", "%", "@", "`") or value.startswith("<<"):
        raise ValueError(f"a YAML construct this does not read: {value[:1]}")
    if value.startswith("["):
        if not value.endswith("]"):
            raise ValueError("a flow sequence over several lines is not read here")
        return [scalar(item) for item in flow_items(value[1:-1])]
    if value[0] in "'\"":
        if len(value) < 2 or value[-1] != value[0]:
            raise ValueError("a quoted scalar over several lines is not read here")
        return value[1:-1].replace("''", "'") if value[0] == "'" else json.loads(value)
    return {"null": None, "~": None, "true": True, "false": False}.get(value, value)


class Yaml:
    """The YAML Compose files here are written in, read without a YAML library (the Docker image has none): block
    mappings and sequences, one-line flow sequences, plain and quoted scalars, literal and folded blocks, comments.
    An anchor, alias, tag, flow mapping, merge key or document marker raises ValueError, so a file this cannot read
    fails its check instead of passing unread."""

    def __init__(self, source):
        self.lines, self.at = source.lstrip("﻿").splitlines(), 0

    def load(self):
        indent = self.indent()
        value = None if indent < 0 else self.node(indent)
        if self.indent() >= 0:
            raise ValueError(f"line {self.at + 1} is not read here")
        return value

    def indent(self):
        """The next content line's indent, past blank and comment lines; -1 at the end."""
        while self.at < len(self.lines) and not uncomment(self.lines[self.at]).strip():
            self.at += 1
        if self.at == len(self.lines):
            return -1
        line = self.lines[self.at]
        if line.lstrip(" ").startswith("\t") or line.strip() in ("---", "..."):
            raise ValueError(f"line {self.at + 1}: a tab indent or a document marker is not read here")
        return len(line) - len(line.lstrip(" "))

    def dash(self):
        """The text after the line's sequence dash, or None for a line that is no sequence item."""
        line = uncomment(self.lines[self.at]).strip()
        return line[1:].strip() if line == "-" or line.startswith("- ") else None

    def node(self, indent):
        return self.sequence(indent) if self.dash() is not None else self.mapping(indent)

    def mapping(self, indent):
        out = {}
        while self.indent() == indent and self.dash() is None:
            pair = split_key(uncomment(self.lines[self.at]).strip())
            if pair is None or pair[0] in out or pair[0] == "<<":
                raise ValueError(f"line {self.at + 1}: no key, a key given twice, or a merge key")
            self.at += 1
            out[pair[0]] = self.value(pair[1], indent)
        return out

    def sequence(self, indent):
        out = []
        while self.indent() == indent and (item := self.dash()) is not None:
            if split_key(item):  # "- key: value" opens a mapping on the dash's own line
                self.lines[self.at] = " " * (indent + 2) + item
                out.append(self.mapping(indent + 2))
            else:
                self.at += 1
                out.append(self.value(item, indent))
        return out

    def value(self, rest, indent):
        if rest[:1] in ("|", ">"):
            return self.block(rest, indent)
        if rest:
            return scalar(rest)
        below = self.indent()
        if below > indent or below == indent and self.dash() is not None:
            return self.node(below)
        return None

    def block(self, header, indent):
        if not re.fullmatch(r"[|>][-+]?", header):
            raise ValueError(f"line {self.at}: a block header this does not read")
        lines = []
        while self.at < len(self.lines) and (not self.lines[self.at].strip() or
                                             len(self.lines[self.at]) - len(self.lines[self.at].lstrip(" ")) > indent):
            lines.append(self.lines[self.at])
            self.at += 1
        kept = 0
        while lines and not lines[-1].strip():
            lines.pop()
            kept += 1
        margin = min((len(line) - len(line.lstrip(" ")) for line in lines if line.strip()), default=0)
        body = [line[margin:] for line in lines]
        joined = "\n".join(body) if header[0] == "|" else " ".join(body)
        return joined if header.endswith("-") else joined + "\n" * (1 + kept * header.endswith("+"))


def interpolate(value):
    """A Compose value as `docker compose config` resolves it with no variable set: each default taken."""
    def one(match):
        if match.group(0) == "$$":
            return "$"
        return match.group(3) if match.group(2) in ("-", ":-") else ""
    return re.sub(r"\$\$|\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?[-?+])([^}]*))?\}|\$[A-Za-z_][A-Za-z0-9_]*", one, value)


def compose_services(source, digests):
    """Each Compose service that would run Monty, Code or Tavily, from the file resolved as `docker compose config`
    resolves it with no variable set: [service, what, value]."""
    document = Yaml(source).load() or {}
    if not isinstance(document, dict) or "include" in document:
        raise ValueError("a Compose file that includes others is not resolved here")
    found = []
    for service, spec in (document.get("services") or {}).items():
        if not isinstance(spec, dict) or "extends" in spec:
            raise ValueError(f"service {service}: a definition that extends another is not resolved here")
        image = interpolate(str(spec.get("image") or ""))
        if RETIRED_NAME.search(service) or RETIRED_NAME.search(image.split("@")[0]) \
                or set(re.findall(r"sha256:[0-9a-f]{64}", image)) & digests:
            found.append([service, "image", image])
        build = spec.get("build")
        context = interpolate(str(build.get("context", "") if isinstance(build, dict) else build or ""))
        found += [[service, "build", context]] if RETIRED_NAME.search(context) else []
        options = [interpolate(str(option)) for option in spec.get("security_opt") or []]
        found += [[service, "security_opt", option] for option in options if RETIRED_NAME.search(option)]
        env = spec.get("environment") or {}
        keys = list(env) if isinstance(env, dict) else [str(item).split("=", 1)[0] for item in env]
        found += [[service, "environment", key] for key in keys if RETIRED_ENV.match(key)]
    return found


# ---------------------------------------------------------------- fresh install

def retired_images(root, files):
    """The Monty image's identities the history recorded: its image IDs, OCI manifest and config digests."""
    found = set()
    for name in files:
        field = IMAGE_RECORDS.get(name.rsplit("/", 1)[-1], "-")
        if not name.startswith("artifacts/EXT-023/") or field == "-":
            continue
        data = blob(root, name).decode("utf-8")
        if field is None:
            found.add(data.strip())
            continue
        value = json.loads(data)
        value = value[0] if isinstance(value, list) else value
        for key in field if isinstance(field, tuple) else (field,):
            found.add(value[key]["digest"] if isinstance(value[key], dict) else value[key])
    return {digest for digest in found if re.fullmatch(r"sha256:[0-9a-f]{64}", digest)}


def manifest_hits(manifest):
    """A plugin manifest's Code or Tavily declarations: [what, value]."""
    found = [["id", manifest["id"]]] if manifest.get("id") in RETIRED_IDS else []
    found += [["program", manifest["program"]]] if manifest.get("program") in RETIRED_PROGRAMS else []
    found += [["grant", g] for g in manifest.get("grants", []) if g in RETIRED_GRANTS | RETIRED_METHODS]
    found += [["tool", t.get("name")] for t in manifest.get("tools", []) if t.get("name") in RETIRED_TOOLS]
    return found + [["env", e] for e in manifest.get("env", []) if RETIRED_ENV.match(e)]


def packages(base, source):
    """The package names a lock or project file resolves: Cargo.lock and uv.lock entries, pyproject dependencies."""
    data = tomllib.loads(source)
    if base != "pyproject.toml":
        return [entry.get("name", "") for entry in data.get("package", [])]
    project = data.get("project", {})
    wanted = [*project.get("dependencies", []),
              *(dep for group in project.get("optional-dependencies", {}).values() for dep in group)]
    return [m.group(0) for dep in wanted if (m := re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", dep.strip()))]


def retired_package(name):
    normal = re.sub(r"[-_.]+", "-", name.lower())
    return normal in RETIRED_PACKAGES or bool(RETIRED_NAME.search(normal))


def declarations(root, names, digests):
    """What the install files among names declare once parsed that Code, Monty or Tavily would: plugin manifests,
    Compose services and lock entries, each [file, what, value...]."""
    found = {"manifests": [], "compose": [], "locks": []}
    for name in names:
        path, base = root / name, name.rsplit("/", 1)[-1]
        if not path.is_file():
            continue
        if re.fullmatch(r"plugin[^/]*\.toml", base):
            found["manifests"] += [[name, *hit] for hit in manifest_hits(tomllib.loads(path.read_text("utf-8")))]
        elif base.endswith((".yaml", ".yml")) and (name.startswith("deploy/") or "compose" in base):
            found["compose"] += [[name, *hit] for hit in compose_services(path.read_text("utf-8"), digests)]
        elif base in ("Cargo.lock", "uv.lock", "pyproject.toml"):
            found["locks"] += [[name, "package", p] for p in packages(base, path.read_text("utf-8"))
                               if retired_package(p)]
        elif base == "native.lock.json":
            methods = {m for entry in json.loads(path.read_bytes()).get("native", {}).values()
                       for m in entry.get("methods", [])}
            found["locks"] += [[name, "method", m] for m in sorted(methods & RETIRED_METHODS)]
    return found


def retired_units(units):
    removed = tuple(path + "/" for path in REMOVED)

    def under(value):
        return isinstance(value, str) and (value.rstrip("/") + "/").startswith(removed)
    return sorted(ident for ident, unit in units.items()
                  if ident in RETIRED_UNITS or RETIRED_NAME.search(ident) or under(unit.get("path"))
                  or any(under(p) for p in unit.get("check_paths", []))
                  or under((unit.get("source") or {}).get("sdk_contract")))


def install_controls(checks, digests):
    """The install check run on small install files: Astra's three misses are found, and a comment that only says
    "No Monty required" is not, although the term scan names it."""
    digest = sorted(digests)[0]
    plain = {"plugins/control/plugin.toml": '# No Monty required: this plugin reads web pages.\nid = "control"\n'
                                            'program = "yuki-control"\ngrants = ["tool.call"]\nenv = []\n',
             "deploy/compose/control.yaml": "# No Monty required\nservices:\n  core:\n    image: yuki-core@sha256:"
                                            + "0" * 64 + "\n    environment:\n      TZ: ${YUKI_TIMEZONE:-UTC}\n"}
    retired = {"plugins/control/plugin.toml": plain["plugins/control/plugin.toml"].replace(
                   '["tool.call"]', '["tool.call", "tool.schema"]')
               + '\n[[tools]]\nname = "code_a"\ndescription = "x"\nschema = {type="object"}\n',
               "deploy/compose/control.yaml": plain["deploy/compose/control.yaml"]
               + f"  worker:\n    image: '{digest}'\n    read_only: true\n"}
    seen = {}
    for label, written in (("plain", plain), ("retired", retired)):
        with tempfile.TemporaryDirectory(prefix="ext074-install-") as work:
            for name, body in written.items():
                (Path(work) / name).parent.mkdir(parents=True, exist_ok=True)
                (Path(work) / name).write_text(body, encoding="utf-8")
            seen[label] = {"declared": declarations(Path(work), sorted(written), digests),
                           "terms": hits(Path(work), sorted(written), TERMS)}
    checks.equal("the install check finds a Code tool named code_a, the method tool.schema and a Monty image given "
                 "by its digest alone", seen["retired"]["declared"],
                 {"manifests": [["plugins/control/plugin.toml", "grant", "tool.schema"],
                                ["plugins/control/plugin.toml", "tool", "code_a"]],
                  "compose": [["deploy/compose/control.yaml", "worker", "image", digest]], "locks": []},
                 "fresh-install")
    checks.check("the install check passes files that name Monty only in a comment, which the term scan names",
                 seen["plain"]["declared"] == {"manifests": [], "compose": [], "locks": []}
                 and bool(seen["plain"]["terms"]), "fresh-install", detail=seen["plain"], observed=seen["plain"])
    return seen


def fresh_install(checks, root, files, evidence):
    units = catalog(root)
    checks.equal("the release catalog holds no Code, Monty or Tavily unit", retired_units(units), [], "fresh-install")
    refusals = {}
    from package import build  # the install's own builder, asked for each retired unit by name
    for ident in RETIRED_UNITS:
        if ident in units:  # never built here: building it is what the card retires
            refusals[ident] = "still a release unit: not built"
            continue
        with tempfile.TemporaryDirectory(prefix="ext074-package-") as work:
            try:
                build(root, ident, Path(work) / "out")
                refusals[ident] = "built"
            except ValueError as error:
                refusals[ident] = str(error)
    checks.equal("ci/package.py builds no retired unit", refusals,
                 {ident: f"unknown release unit: {ident}" for ident in RETIRED_UNITS}, "fresh-install")
    paths = [unit["path"].rstrip("/") + "/" for unit in units.values()]
    surfaces = [n for n in files if n in SURFACE_FILES or n.startswith(SURFACES) or n.startswith(tuple(paths))]
    digests = retired_images(root, files)
    checks.check("the history names the Monty image by its digests", len(digests) >= 3, "fresh-install",
                 observed=sorted(digests))
    declared = declarations(root, surfaces, digests)
    checks.equal("no plugin manifest a fresh install reads declares a Code or Tavily program, tool, grant, method or "
                 "environment", declared["manifests"], [], "fresh-install")
    checks.equal("no Compose service a fresh install starts runs a Monty, Code or Tavily image, build, profile or "
                 "environment", declared["compose"], [], "fresh-install")
    checks.equal("no lock a fresh install resolves holds a Code, Monty or Tavily package or Host method",
                 declared["locks"], [], "fresh-install")
    controls = install_controls(checks, digests)
    # What still names them, outside anything installed: yuki-core's signed contracts, kept byte for byte.
    contracts = hits(root, [n for n in files if n.startswith(("vendor/", "compat/"))], ("composition.", "tavily"))
    evidence["retired-capabilities.json"].update(
        catalog_units=sorted(units), package_refusals=refusals, install_surfaces=len(surfaces), declared=declared,
        retired_image_digests=sorted(digests), controls=controls,
        term_scan={"diagnostic": "the retired names as plain text in the install surfaces; it fails nothing",
                   "terms": list(TERMS), "hits": hits(root, surfaces, TERMS)},
        core_contract_mentions={"owner": "yuki-core (CORE-063 retires its side; CORE-042 keeps its history reader)",
                                "why_kept": "signed Host contracts and SDK crates, kept byte for byte; no unit "
                                            "requests their grants or calls their methods",
                                "files": sorted({name for name, _ in contracts})},
        inert_fields={"code_direct": sorted(n for n in surfaces if (b := text(root, n)) and "code_direct" in b),
                      "why_kept": "a tool field yuki-core keeps for install revision stability and never reads "
                                  "(src/tools/registry.rs); it declares no Code capability"})


# ---------------------------------------------------------------- old receipts through the kept reader

def receipt_cases(root, files):
    """Each old Code run folder: every file it holds, and every member the manifest its run wrote, there or in a
    parent folder, lists for it."""
    cases = {}
    for name in files:
        if not (name.startswith(("artifacts/EXT-023/", "artifacts/EXT-024/")) and name.endswith("/wire.jsonl")):
            continue
        folder = name.rsplit("/", 1)[0]
        present = {n[len(folder) + 1:]: blob(root, n) for n in files
                   if n.startswith(folder + "/") and "/" not in n[len(folder) + 1:]}
        manifest, place, parts = None, None, folder.split("/")
        for depth in range(len(parts), 2, -1):
            base = "/".join(parts[:depth])
            if f"{base}/manifest.json" not in files:
                continue
            listed = json.loads(blob(root, f"{base}/manifest.json")).get("files")
            prefix = folder[len(base) + 1:] + "/" if depth < len(parts) else ""
            members = {k[len(prefix):]: v for k, v in (listed or {}).items()
                       if k.startswith(prefix) and "/" not in k[len(prefix):]}
            if members:
                manifest, place = members, f"{base}/manifest.json"
                break
        cases[folder] = {"files": present, "manifest": manifest, "manifest_file": place}
    return cases


def materialize(root, cases, tree, skip=()):
    """The run folders written out as their runs left them, each with the manifest its run wrote; skip names files
    left out. Returns each folder's path."""
    folders = {}
    for name, case in cases.items():
        folder = Path(tree) / name
        folder.mkdir(parents=True, exist_ok=True)
        for member, data in case["files"].items():
            if member not in skip:
                (folder / member).write_bytes(data)
        if case["manifest_file"]:
            (Path(tree) / case["manifest_file"]).write_bytes(blob(root, case["manifest_file"]))
        folders[name] = str(folder)
    return folders


def forgotten_record():
    """A Code run in the original wire format whose child result is then forgotten: the script, the child's
    arguments and result, the snapshot that fed the result back, the final output, the binding delivery and the
    paid request all carry CANARY; then the Host asks the owner to forget the run's source and the owner says it
    did. Synthetic: no VM made it."""
    p, c, h, e = (FORGOTTEN[k] for k in ("parent", "child", "handle", "execution"))
    state = {"operation": p, "next": 1, "native": {
        "counters": {"denied_calls": 0, "feeds": 1, "output_bytes": 0, "suspensions": 2},
        "outcome": {"call": {"name": "send", "args": [{"text": CANARY}], "result": {"echo": CANARY}}}}}
    raw = json.dumps(state, sort_keys=True).encode()
    snap = sha256(raw)
    receipt = {"id": c, "parent": p, "namespace": e, "ordinal": 0, "state": "confirmed", "result": {"echo": CANARY}}
    sent = [
        ("from_host", {"id": "host-1", "method": "tool.call", "params": {
            "name": "code_a", "handle": h, "operation": p, "ordinal": None, "parent": None, "revision": "0" * 64,
            "arguments": {"code": f"a = yuki_send({{'text': '{CANARY}'}})\na"}}}),
        ("from_plugin", {"id": 10, "method": "code.sources", "params": {"handle": h, "limit": 1}}),
        ("from_host", {"id": 10, "result": {"next_cursor": None, "sources": [7]}}),
        ("from_plugin", {"id": 11, "method": "code.snapshot.put", "params": {
            "handle": h, "offset": 0, "size": len(raw), "sha256": snap, "snapshot": snap, "codec": "0" * 64,
            "bytes": base64.b64encode(raw).decode()}}),
        ("from_host", {"id": 11, "result": {"complete": True, "next_offset": len(raw), "snapshot": snap}}),
        ("from_plugin", {"id": 12, "method": "tool.invoke", "params": {
            "handle": h, "name": "send", "ordinal": 0, "feed_index": 0, "engine_call_id": "0", "checkpoint": 0,
            "snapshot": snap, "arguments": {"text": CANARY}}}),
        ("from_host", {"id": 12, "result": {
            "can_feed": True, "fed": False, "state": "confirmed", "operation": c, "ordinal": 0, "feed_index": 0,
            "engine_call_id": "0", "execution": e, "handle": h, "checkpoint": 1, "receipt": receipt}}),
        ("from_plugin", {"id": 13, "method": "tool.resume", "params": {
            "handle": h, "ordinal": 0, "feed_index": 0, "engine_call_id": "0",
            "ack": {"checkpoint": 1, "feed_index": 0, "snapshot": snap}}}),
        ("from_host", {"id": 13, "result": {"can_feed": False, "fed": True, "state": "confirmed", "operation": c,
                                             "ordinal": 0, "feed_index": 0, "engine_call_id": "0", "execution": e,
                                             "checkpoint": 2, "fed_snapshot": snap, "receipt": receipt}}),
        ("from_plugin", {"id": "host-1", "result": {"ok": True, "data": {
            "status": "completed", "children": 1, "counters": state["native"]["counters"],
            "outcome": {"call": None, "failure": None, "output": [receipt], "stdout": CANARY}}}}),
        ("from_host", {"id": "host-2", "method": "forget.request",
                       "params": {"key": "forget-074", "watermark": 3, "sources": [7]}}),
        ("from_plugin", {"id": "host-2", "result": {"key": "forget-074", "watermark": 3,
                                                    "proof": "native-workers-stopped-and-volatile-snapshots-erased"}}),
    ]
    wire = "".join(json.dumps({"direction": d, "frame": {"jsonrpc": "2.0", **f}, "forwarded": True}) + "\n"
                   for d, f in sent)
    result = {"status": "PASS", "candidate_only": True, "mode": "forgotten", "restarts": 0, "wire_count": 1,
              "plugin_sha256": "0" * 64,
              "deliveries": [{"arguments": {"text": CANARY}, "execution": e, "operation": c, "tool": "send"}]}
    files = {"wire.jsonl": wire.encode(), "result.json": json.dumps(result).encode(),
             "model.json": json.dumps([{"messages": [{"role": "user", "content": CANARY}]}]).encode(),
             "after.json": json.dumps({"attempts": [[f"{e}:logical:0:http:0", "response", None]],
                                       "execution": e, "state": "completed"}).encode()}
    return files, base64.b64encode(raw).decode()


def import_receipts(root, cases, folders):
    """Every case through the kept reader in an audited child Python, from its bytes and from its folder on disk:
    the reports, and what the hook saw."""
    payload = {"cases": {name: {"files": {k: base64.b64encode(v).decode() for k, v in item["files"].items()},
                                "manifest": item["manifest"]} for name, item in cases.items()},
               "folders": folders}
    done = subprocess.run([sys.executable, "-B", "-I", "-c", DRIVER, str(root / "ci")],
                          input=json.dumps(payload).encode(), capture_output=True, timeout=300)
    if done.returncode:
        raise RuntimeError(f"the reader's child exited {done.returncode}: "
                           + done.stderr.decode("utf-8", errors="replace")[-1500:])
    return json.loads(done.stdout)


def load_reader(root):
    """The kept reader as a caller imports it, for the cases built in memory here."""
    spec = importlib.util.spec_from_file_location("ext074_legacy_code", root / READER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def attempt(call):
    """call()'s value, or what it raised by name: a red run says why."""
    try:
        return call()
    except Exception as error:  # noqa: BLE001 - what the reader raised is what the check reports
        return {"raised": type(error).__name__}


def children(report):
    """The children a report names, by the fields the Host's receipts give them, with any field that claims a
    dispatch, ACK or feed besides them; or what the reader raised."""
    if "raised" in report:
        return report
    return [{**{key: child.get(key) for key in CHILD},
             **{key: child[key] for key in ("dispatched", "acknowledged", "fed") if key in child}}
            for op in report.get("operations", []) for child in op.get("children", [])]


def frames(files):
    return [json.loads(line) for line in files["wire.jsonl"].decode("utf-8").splitlines() if line.strip()]


def journal(files, rows):
    return {**files, "wire.jsonl": "".join(json.dumps(row) + "\n" for row in rows).encode()}


def row(direction, frame):
    return {"direction": direction, "frame": {"jsonrpc": "2.0", **frame}, "forwarded": True}


def refused(method, code=HOST_DENIED):
    return {"method": method, "ack": method == "tool.resume", "code": code}


def contents(files):
    """What an old run's own content was: each script the model sent Code, and each child argument text."""
    found = set()
    for line in files.get("wire.jsonl", b"").decode("utf-8").splitlines():
        frame = json.loads(line).get("frame", {})
        params = frame.get("params") or {}
        if frame.get("method") == "tool.call" and isinstance((params.get("arguments") or {}).get("code"), str):
            found.add(params["arguments"]["code"])
        if frame.get("method") == "tool.invoke":
            found |= {v for v in (params.get("arguments") or {}).values() if isinstance(v, str) and len(v) >= 8}
    return found


def strings(value):
    """Every string a decoded report holds, keys included."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in (*strings(k), *strings(v))]
    if isinstance(value, list):
        return [s for v in value for s in strings(v)]
    return []


def leaked(report, items):
    """The items found in any string of the decoded report: a multi-line script is compared as its text, never as
    its JSON escape."""
    held = strings(report)
    return sorted(item for item in items if any(item in s for s in held))


def unknown_import(checks, cases, imported, evidence):
    reports = imported["reports"]
    real = [name for name in cases if name.startswith("artifacts/")]
    checks.equal("every old Code wire journal imports through the kept reader", sorted(reports), sorted(cases),
                 "unknown-import")
    checks.check("each import is legacy read-only, executes nothing and is readable",
                 all(r.get("disposition") == "legacy-readonly" and r.get("executable") is False
                     and "unreadable" not in r for r in reports.values()), "unknown-import")
    checks.check("the audit hook was live: it saw its own probe", imported["events"].get("sys._getframe", 0) >= 1,
                 "unknown-import")
    checks.equal("the import ran no process, socket, compile, exec, import or write", imported["violations"], [],
                 "unknown-import")
    checks.equal("read_folder() reports each old run folder on disk as read_case() does from its bytes",
                 imported.get("folders"), {name: reports.get(name) for name in real}, "unknown-import")
    for name in UNKNOWN:
        report = reports.get(name, {})
        recorded = json.loads(cases[name]["files"]["result.json"])["deliveries"]
        checks.equal(f"{name}: its one child is the Host's, unknown, attempted once, never ACKed or fed",
                     children(report), [{"ordinal": 0, "attempts": 1, "operation": recorded[0]["operation"],
                                         "state": "unknown", "ack_sent": 0, "ack_accepted": False, "refusals": []}],
                     "unknown-import")
        checks.equal(f"{name}: the import adds no child effect to the {len(recorded)} its run recorded",
                     ((report.get("deliveries") or {}).get("result.json") or {}).get("count"), len(recorded),
                     "unknown-import")
    scripts = sorted({item for name in real for item in contents(cases[name]["files"]) if "\n" in item})
    checks.equal("no script or child argument of an old run comes back in its import",
                 sorted(name for name in real if leaked(reports.get(name, {}), contents(cases[name]["files"]))), [],
                 "unknown-import")
    sample = reports.get(real[0], {}) if real else {}
    planted = {script: leaked({**sample, "planted": {"note": script}}, [script]) for script in scripts}
    checks.check("the leak check finds each of the real multi-line scripts planted in a report",
                 len(planted) == 3 and all(found == [script] for script, found in planted.items()), "unknown-import",
                 detail=planted, observed=len(planted))
    checks.equal("each old run's import is verified against every member the manifest its run wrote lists for it",
                 sorted(name for name in real if (reports.get(name, {}).get("verified") or {}).get("ok") is not True),
                 [], "unknown-import")
    checks.check("a run whose folder holds no manifest is not verified",
                 (reports.get("synthetic/forgotten", {}).get("verified") or {}).get("ok") is False, "unknown-import",
                 detail=reports.get("synthetic/forgotten", {}).get("verified"))
    evidence["legacy-code-readonly.json"].update(
        imports={name: reports.get(name) for name in sorted(real)},
        audit={"events": imported["events"], "violations": imported["violations"],
               "entries": ["read_case() from bytes", "read_folder() from the run folders written out"]})


# ---------------------------------------------------------------- what the Host recorded, item by item

def script_output(checks, reader, record):
    """B1: the script's own output names no child; identity fields have their types."""
    rows = frames(record)[:10]  # the synthetic run to its answer, before the forget
    hosted = [{"ordinal": 0, "attempts": 1, "operation": FORGOTTEN["child"], "state": "confirmed", "ack_sent": 1,
               "ack_accepted": True, "refusals": []}]
    seen = {}
    for label, output in (("42", 42), ("a list shaped like a receipt",
                                       [{"ordinal": 0, "id": "row-10", "state": "Oregon"}])):
        changed = json.loads(json.dumps(rows))
        changed[9]["frame"]["result"]["data"]["outcome"]["output"] = output
        seen[label] = children(attempt(lambda: reader.read_case(journal(record, changed))))
        checks.equal(f"a script's output of {label} names and changes no child: the child is the Host's receipt",
                     seen[label], hosted, "unknown-import")
    typed = json.loads(json.dumps(rows))
    typed[6]["frame"]["result"]["operation"] = 42
    report = attempt(lambda: reader.read_case(journal(record, typed)))
    seen["typed"] = {"unreadable": report.get("unreadable"), "operations": "operations" in report}
    checks.equal("a Host receipt whose child operation is no string makes the run unreadable at that line",
                 {"file": (report.get("unreadable") or {}).get("file"), "line": (report.get("unreadable") or {}).get(
                     "line"), "operations": "operations" in report},
                 {"file": "wire.jsonl", "line": 7, "operations": False}, "unknown-import")
    return seen


def host_children(checks, reader, cases, imported):
    """B3: attempts, created children, ACKs sent and ACKs accepted apart, against the Host's own records."""
    seen = {}

    def journal_only(name):
        return attempt(lambda: reader.read_case({"wire.jsonl": cases[name]["files"]["wire.jsonl"]}))
    for key in ("refusal", "control"):
        name = REFUSED[key]
        composition = json.loads(cases[name]["files"]["result.json"])["paired"]["code-original"]["result"][
            "composition"]
        hosted = {child["ordinal"]: child for child in composition["children"]}
        expected = [{"ordinal": ordinal, "attempts": 1, "operation": hosted[ordinal]["operation"],
                     "state": hosted[ordinal]["state"], "ack_sent": 1, "ack_accepted": hosted[ordinal]["fed"],
                     "refusals": []} for ordinal in sorted(hosted)]
        expected.append({"ordinal": len(hosted), "attempts": 1, "operation": None, "state": None, "ack_sent": 0,
                         "ack_accepted": False, "refusals": [refused("tool.invoke")]})
        seen[name] = children(journal_only(name))
        made = len([c for c in seen[name] if c.get("operation")]) if isinstance(seen[name], list) else seen[name]
        checks.equal(f"{name}: the children read are the {composition['child_count']} the Host's composition "
                     "counted", made, composition["child_count"], "unknown-import")
        checks.equal(f"{name}: each attempt the Host refused with {HOST_DENIED} is kept as refused, never as a "
                     "created child", seen[name], expected, "unknown-import")
    name = REFUSED["ack"]
    native = json.loads(cases[name]["files"]["native-feed-ack.json"])
    receipt = native["first_receipt"]["result"]
    seen[name] = children(journal_only(name))
    checks.equal(f"{name}: the ACK it sent and the Host refused with {native['ack_denial']['error']['code']} is "
                 "sent, not accepted", seen[name],
                 [{"ordinal": 0, "attempts": 1, "operation": receipt["operation"], "state": receipt["state"],
                   "ack_sent": 1, "ack_accepted": False,
                   "refusals": [refused("tool.resume", native["ack_denial"]["error"]["code"])]}], "unknown-import")
    checks.equal("the three refusals read from the whole run folder are what their journals alone say",
                 {n: children(imported["reports"].get(n, {})) for n in REFUSED.values()},
                 {n: seen[n] for n in REFUSED.values()}, "unknown-import")
    return seen


def dated_records(checks, cases, imported):
    """B4: the two dated receipt formats, each by its source and the point of the journal it was written at."""
    name = REFUSED["ack"]
    files = cases[name]["files"]
    native = json.loads(files["native-feed-ack.json"])
    line = next((at + 1 for at, r in enumerate(frames(files)) if r["frame"] == native["ack_denial"]), None)
    delivered = (imported["reports"].get(name, {}).get("deliveries") or {}).get("native-feed-ack.json")
    checks.equal(f"{name}: the deliveries its native-feed-ack.json recorded at the ACK refusal are read by identity",
                 delivered, {"field": "actual_receiver",
                             "watermark": {"at": "native-feed-ack.json ack_denial", "wire_line": line},
                             "count": len(native["actual_receiver"]),
                             "entries": [{k: d[k] for k in ("operation", "tool", "execution")}
                                         for d in native["actual_receiver"]]}, "unknown-import")
    files = cases[CUT]["files"]
    before, cut = json.loads(files["before-1.json"]), json.loads(files["cut-1.json"])
    line = next((at + 1 for at, r in enumerate(frames(files))
                 if r["frame"] == cut["frame"] and r.get("forwarded") is False), None)
    states = {}
    for entry in before["attempts"]:
        states[entry[1]] = states.get(entry[1], 0) + 1
    paid = imported["reports"].get(CUT, {}).get("paid") or {}
    checks.equal(f"{CUT}: the paid attempts its before-1.json recorded at cut 1 are read as that moment's",
                 (paid.get("attempts") or {}).get("before-1.json"),
                 {"field": "attempts", "watermark": {"at": "cut-1.json", "wire_line": line}, "final": False,
                  "count": len(before["attempts"]), "states": states}, "unknown-import")
    checks.equal(f"{CUT}: a record made at a cut gives no final paid total", (paid.get("requests") or {}).get("count"),
                 None, "unknown-import")
    return {"deliveries": delivered, "paid": paid}


def manifest_members(checks, reader, root, cases):
    """B5: every member of the run's manifest the reader reads is accounted for: missing, unlisted, mismatched."""
    name = REFUSED["ack"]
    files, members = cases[name]["files"], cases[name]["manifest"]
    fields = ("ok", "missing", "unlisted", "mismatched")

    def verified(given):
        report = attempt(lambda: reader.read_case(given, members))
        return report if "raised" in report else {k: (report.get("verified") or {}).get(k) for k in fields}
    seen = {"journal alone": verified({"wire.jsonl": files["wire.jsonl"]}),
            "an unlisted binding.json": verified({**files, "binding.json": b"[]\n"}),
            "a changed model.json": verified({**files, "model.json": files["model.json"] + b"\n"})}
    expected = {"journal alone": {"ok": False, "missing": ["model.json", "native-feed-ack.json"], "unlisted": [],
                                  "mismatched": []},
                "an unlisted binding.json": {"ok": False, "missing": [], "unlisted": ["binding.json"],
                                             "mismatched": []},
                "a changed model.json": {"ok": False, "missing": [], "unlisted": [], "mismatched": ["model.json"]}}
    for label in expected:
        checks.equal(f"{name} with {label}: not verified, and each member accounted for apart", seen[label],
                     expected[label], "unknown-import")
    with tempfile.TemporaryDirectory(prefix="ext074-member-") as tree:
        folder = materialize(root, {name: cases[name]}, tree, skip=("model.json",))[name]
        report = attempt(lambda: reader.read_folder(folder))
        seen["folder without model.json"] = report if "raised" in report else {
            k: (report.get("verified") or {}).get(k) for k in fields}
    checks.equal(f"{name} on disk without its model.json: read_folder() names it missing and does not verify",
                 seen["folder without model.json"],
                 {"ok": False, "missing": ["model.json"], "unlisted": [], "mismatched": []}, "unknown-import")
    return seen


def malformed(checks, root, reader, record, folders, imported, cases):
    """B6: a malformed line or file is named by file, line and error type, and the other folders still report."""
    lines = record["wire.jsonl"].decode("utf-8").splitlines(keepends=True)
    rows = frames(record)
    sources = json.loads(json.dumps(rows))
    sources[2]["frame"]["result"]["sources"] = "7"
    variants = {
        "a journal line that is JSON null": ({**record, "wire.jsonl": "".join(lines[:3] + ["null\n"] + lines[3:])
                                              .encode()}, "wire.jsonl", 4),
        "a journal line that is no JSON": ({**record, "wire.jsonl": "".join(lines[:3] + ["{\n"] + lines[3:])
                                            .encode()}, "wire.jsonl", 4),
        "a frame that is no object": (journal(record, rows[:3] + [{"direction": "from_host", "frame": [],
                                                                   "forwarded": True}] + rows[3:]), "wire.jsonl", 4),
        "a Host page of sources that is no list": (journal(record, sources), "wire.jsonl", 3),
        "a result.json that is no object": ({**record, "result.json": b"[]"}, "result.json", None),
        "an after.json whose attempts are no list": ({**record, "after.json": b'{"attempts": 3}'}, "after.json", None),
    }
    seen = {}
    for label, (files, name, line) in variants.items():
        report = attempt(lambda: reader.read_case(files))
        found = report.get("unreadable")
        seen[label] = found if found is not None else {"raised": report.get("raised")}
        checks.equal(f"{label} is named unreadable by its file and line, and nothing of it is returned",
                     {"keys": sorted(found) if isinstance(found, dict) else None,
                      "where": [found.get("file"), found.get("line")] if isinstance(found, dict) else report,
                      "operations": "operations" in report},
                     {"keys": ["error", "file", "line"], "where": [name, line], "operations": False}, "unknown-import")
    good = [folders[REFUSED["refusal"]], folders[UNKNOWN[1]]]
    with tempfile.TemporaryDirectory(prefix="ext074-cli-") as work:
        bad = Path(work) / "malformed"
        bad.mkdir()
        (bad / "wire.jsonl").write_bytes(b"null\n")
        given = [good[0], str(bad), good[1]]
        done = subprocess.run([sys.executable, "-B", "-I", str(root / READER), *given], capture_output=True,
                              timeout=120)
    try:
        printed = json.loads(done.stdout)
    except ValueError:
        printed = None
    kept = {REFUSED["refusal"]: good[0], UNKNOWN[1]: good[1]}
    found = (printed or {}).get(str(bad), {}).get("unreadable") if isinstance(printed, dict) else None
    last = (done.stderr.decode("utf-8", "replace").strip().splitlines() or [""])[-1]
    seen["cli"] = {"exit": done.returncode, "malformed": found, "raised": last.split(":", 1)[0][:80]}
    checks.equal("the CLI given a folder whose journal is one null line among good folders reports every folder: "
                 "the malformed one by file and line, the others in full, and exits 1",
                 {"exit": done.returncode, "every folder": sorted(printed) == sorted(given)
                  if isinstance(printed, dict) else None,
                  "malformed": [found.get("file"), found.get("line")] if isinstance(found, dict) else None,
                  "kept": {n: (printed or {}).get(p) == imported.get("folders", {}).get(n) for n, p in kept.items()}
                  if isinstance(printed, dict) else None},
                 {"exit": 1, "every folder": True, "malformed": ["wire.jsonl", 1],
                  "kept": {n: True for n in kept}}, "unknown-import")
    seen.update(handles(checks, root, reader, cases[CATALOG]["files"], good))
    return seen


def handles(checks, root, reader, files, good):
    """B6: a handle is looked up only where an answer needs the operation, and type-checked first: one that is no
    string changes nothing on an RPC whose answer names no operation, and is unreadable at its request's line on one
    the reader reads; the CLI reports a folder of the first kind among good folders."""
    original = frames(files)
    at = next(n for n, r in enumerate(original, 1) if r["frame"].get("method") == "tool.catalog")
    odd = json.loads(json.dumps(original))
    odd[at - 1]["frame"]["params"]["handle"] = []
    plain = attempt(lambda: reader.read_case(journal({}, original[:at + 1])))
    report = attempt(lambda: reader.read_case(journal({}, odd[:at + 1])))
    seen = {"a tool.catalog handle that is no string": report}
    checks.equal(f"a tool.catalog request whose handle is no string (line {at}) changes nothing: its answer names no "
                 "operation, so the reader never looks the handle up",
                 {"report": report, "unmodified reads": "operations" in plain},
                 {"report": plain, "unmodified reads": True}, "unknown-import")
    invoke = next(n for n, r in enumerate(original, 1)
                  if r["frame"].get("method") == "tool.invoke" and r.get("forwarded", True))
    broken = json.loads(json.dumps(original))
    broken[invoke - 1]["frame"]["params"]["handle"] = []
    report = attempt(lambda: reader.read_case(journal({}, broken)))
    found = report.get("unreadable")
    seen["a tool.invoke handle that is no string"] = found if found is not None else report
    checks.equal("a tool.invoke request whose handle is no string is unreadable at the request's line",
                 {"where": [found.get("file"), found.get("line")] if isinstance(found, dict) else report,
                  "operations": "operations" in report},
                 {"where": ["wire.jsonl", invoke], "operations": False}, "unknown-import")
    with tempfile.TemporaryDirectory(prefix="ext074-cli-") as work:
        folder = Path(work) / "catalog-handle"
        folder.mkdir()
        (folder / "wire.jsonl").write_bytes(journal({}, odd)["wire.jsonl"])
        given = [good[0], str(folder), good[1]]
        done = subprocess.run([sys.executable, "-B", "-I", str(root / READER), *given], capture_output=True,
                              timeout=120)
        alone = {path: attempt(lambda path=path: reader.read_folder(path)) for path in given}
    try:
        printed = json.loads(done.stdout)
    except ValueError:
        printed = None
    last = (done.stderr.decode("utf-8", "replace").strip().splitlines() or [""])[-1]
    whole = attempt(lambda: reader.read_case(journal({}, original)))
    seen["cli catalog-handle"] = {"exit": done.returncode, "raised": last.split(":", 1)[0][:80],
                   "fields": [sorted(printed[path]) for path in given] if isinstance(printed, dict)
                   and all(path in printed for path in given) else None,
                   "catalog-handle": (printed or {}).get(str(folder)) if isinstance(printed, dict) else None}
    checks.equal("the CLI given a folder whose tool.catalog handle is no string among good folders reports every "
                 "folder as it reads alone, that one as its journal reads without the bad handle, and exits 0",
                 {"exit": done.returncode, "every folder": printed == alone if isinstance(printed, dict) else None,
                  "catalog-handle": (printed or {}).get(str(folder)) == whole if isinstance(printed, dict) else None},
                 {"exit": 0, "every folder": True, "catalog-handle": True}, "unknown-import")
    return seen


# ---------------------------------------------------------------- forgotten result

def readers(root, files):
    """Every source that parses the Code receipt methods, the kept reader aside."""
    return sorted(name for name in files if name.startswith(CODE_PLACES) and name.endswith(CODE_SUFFIXES)
                  and name != READER and (body := text(root, name)) is not None
                  and any(method in body for method in RECEIPT_METHODS))


def partial_sources(checks, reader, record, cases):
    """B2: a forget hits every operation whose sources were not read in full, and keeps one read in full without
    the forgotten source."""
    rows = frames(record)
    p, h = FORGOTTEN["parent"], FORGOTTEN["handle"]
    snap = rows[3]["frame"]["params"]["snapshot"]

    def page(result):
        return row("from_host", {"id": 10, "result": result})
    recovery = [row("from_host", {"id": "host-3", "method": "code.resume", "params": {
                    "handle": h, "operation": p, "checkpoint": 2, "snapshot": snap, "contract": {}, "children": []}}),
                row("from_plugin", {"id": 20, "method": "code.sources", "params": {"handle": h, "limit": 1}})]
    forgotten = {
        "its one page of sources said more were left (sources [6], next_cursor 6)":
            rows[:2] + [page({"next_cursor": 6, "sources": [6]})] + rows[3:],
        "the page of its sources was never answered": rows[:2] + rows[3:],
        "its sources were read in full as [6], but a recovery's page was never answered":
            rows[:2] + [page({"next_cursor": None, "sources": [6]})] + rows[3:9] + recovery + rows[9:],
    }
    report = attempt(lambda: reader.read_case(journal(record, rows[:2] + [page({"sources": [6]})] + rows[3:])))
    found = report.get("unreadable")
    seen = {"its one page of sources has no next_cursor": found if found is not None else report}
    checks.equal("a forget of source 7 returns nothing of the operation when its one page of sources has no "
                 "next_cursor: the page is unreadable at its line, not read in full",
                 {"where": [found.get("file"), found.get("line")] if isinstance(found, dict) else None,
                  "operations": report.get("operations")}, {"where": ["wire.jsonl", 3], "operations": None},
                 "forgotten-result")
    kept = {"its sources were read in full as [6]": rows[:2] + [page({"next_cursor": None, "sources": [6]})]
            + rows[3:],
            "its sources were read in full and there were none": rows[:2] + [page({"next_cursor": None,
                                                                                   "sources": []})] + rows[3:]}
    for label, changed in forgotten.items():
        report = attempt(lambda: reader.read_case(journal(record, changed)))
        seen[label] = report.get("operations", report)
        checks.equal(f"a forget of source 7 returns only the operation when {label}", seen[label],
                     [{"operation": p, "forgotten": True}], "forgotten-result")
    for label, changed in kept.items():
        report = attempt(lambda: reader.read_case(journal(record, changed)))
        op = next(iter(report.get("operations") or [{}]))
        seen[label] = {"forgotten": op.get("forgotten", False),
                       "children": [c.get("operation") for c in op.get("children", [])]}
        checks.equal(f"a forget of source 7 keeps the operation when {label}", seen[label],
                     {"forgotten": False, "children": [FORGOTTEN["child"]]}, "forgotten-result")
    # The real run recovered twice: each recovery read its sources in full again, as [1].
    files = cases[RECOVERED]["files"]
    recorded = [d["operation"] for d in json.loads(files["result.json"])["deliveries"]]
    original = frames(files)
    parent = next(r["frame"]["params"]["operation"] for r in original if r["frame"].get("method") == "tool.call")
    for source in (2, 1):
        forget = row("from_host", {"id": "host-9", "method": "forget.request",
                                   "params": {"key": "forget-074", "watermark": 3, "sources": [source]}})
        report = attempt(lambda: reader.read_case(journal(files, original + [forget])))
        op = next(iter(report.get("operations") or [{}]))
        seen[f"{RECOVERED} source {source}"] = {
            "operation": op.get("operation"), "forgotten": op.get("forgotten", False),
            "children": [c.get("operation") for c in op.get("children", [])],
            "deliveries": [d.get("operation", d) for d in
                           ((report.get("deliveries") or {}).get("result.json") or {}).get("entries", [])]}
    checks.equal(f"{RECOVERED}: recovered twice, its sources read in full each time as [1]: a forget of source 2 "
                 "keeps its children and deliveries, a forget of source 1 leaves only its operation",
                 {source: seen[f"{RECOVERED} source {source}"] for source in (2, 1)},
                 {2: {"operation": parent, "forgotten": False, "children": recorded, "deliveries": recorded},
                  1: {"operation": parent, "forgotten": True, "children": [],
                      "deliveries": [{"forgotten": True}] * len(recorded)}}, "forgotten-result")
    return seen


def erased_child(checks, reader, record):
    """B1: the Host's erased: true on a child forgets its run for good, with no forget.request after it."""
    rows = frames(record)
    erased = {"handle": FORGOTTEN["handle"], "ordinal": 0, "state": "confirmed", "erased": True, "can_feed": False}
    seen = {}
    # The Host's answer to the child's tool.invoke says erased: the journal ends there, or the Host's receipt for
    # the child's ACK and the run's answer follow it.
    for label, end in (("the journal ends at that answer", 7), ("a later receipt names the child again", 10)):
        changed = json.loads(json.dumps(rows[:end]))
        changed[6]["frame"]["result"] = erased
        report = attempt(lambda: reader.read_case(journal(record, changed)))
        seen[label] = {"operations": report.get("operations", report),
                       "deliveries": ((report.get("deliveries") or {}).get("result.json") or {}).get("entries"),
                       "leaked": leaked(report, [CANARY, FORGOTTEN["child"], FORGOTTEN["execution"]])}
        checks.equal(f"a Host answer that the child's run was erased forgets the run when {label}: only its "
                     "operation, its delivery forgotten, nothing of the child", seen[label],
                     {"operations": [{"operation": FORGOTTEN["parent"], "forgotten": True}],
                      "deliveries": [{"forgotten": True}], "leaked": []}, "forgotten-result")
    return seen


def forgotten_result(checks, root, files, record, snapshot, imported, reader, cases, evidence):
    others = readers(root, files)
    checks.equal("only the kept reader parses Code receipts", others, [], "forgotten-result")
    revived = {}
    with tempfile.TemporaryDirectory(prefix="ext074-forgotten-") as work:
        for name, data in record.items():
            (Path(work) / name).write_bytes(data)
        for name in others:  # a retired reader that is still here gets the forgotten run
            if not name.endswith(".py") or not any(isinstance(node, ast.FunctionDef) and node.name == "inspect_case"
                                                   for node in ast.walk(ast.parse((root / name).read_bytes()))):
                revived[name] = "not run: no inspect_case reader"
                continue
            try:
                module = runpy.run_path(str(root / name), run_name="ext074_retired_reader")
            except BaseException as error:  # noqa: BLE001 - a retired reader that cannot load returns nothing
                revived[name] = f"did not load: {type(error).__name__}"
                continue
            try:
                out = json.dumps(module["inspect_case"](Path(work)), ensure_ascii=False)
                revived[name] = "returned the forgotten result" if CANARY in out else "returned without it"
            except BaseException as error:  # noqa: BLE001
                revived[name] = f"raised {type(error).__name__}"
    checks.equal("no retired reader returns the forgotten result",
                 sorted(n for n, why in revived.items() if why == "returned the forgotten result"), [],
                 "forgotten-result")
    report = imported["reports"].get("synthetic/forgotten", {})
    checks.check("the kept reader returns nothing of the forgotten run",
                 bool(report) and not leaked(report, [CANARY, snapshot]), "forgotten-result",
                 detail=json.dumps(report, ensure_ascii=False)[:2000])
    checks.equal("the kept reader names the forgotten run by its operation and nothing else",
                 report.get("operations"), [{"operation": FORGOTTEN["parent"], "forgotten": True}], "forgotten-result")
    partial = partial_sources(checks, reader, record, cases) if reader else {}
    erased = erased_child(checks, reader, record) if reader else {}
    evidence["legacy-code-readonly.json"]["forgotten"] = {
        "record": "synthetic, original wire format: script, child arguments and result, snapshot, output, "
                  "delivery and paid request all carry one marker, then forget.request for its source",
        "kept_reader": report, "retired_readers": revived, "partial_sources": partial, "erased": erased}


# ---------------------------------------------------------------- history and records

def history(checks, root, files, evidence):
    names = [n for n in files if n.startswith(HISTORY) or n in HISTORY_FILES]
    lines = [f"{n} {sha256(blob(root, n))}" for n in names]
    digest = sha256("\n".join(lines).encode())
    checks.equal("the Code and Tavily history is byte for byte what the base kept",
                 {"files": len(names), "sha256": digest}, {"files": HISTORY_COUNT, "sha256": HISTORY_SHA256})
    broken, absent = [], []
    for name in names:
        if not name.endswith("/manifest.json"):
            continue
        listed = json.loads(blob(root, name)).get("files")
        base = name.rsplit("/", 1)[0]
        for member, expected in (listed or {}).items() if isinstance(listed, dict) else ():
            if f"{base}/{member}" not in files:
                absent.append(f"{base}/{member}")
            elif sha256(blob(root, f"{base}/{member}")) != expected:
                broken.append(f"{base}/{member}")
    checks.equal("every old Code receipt still matches the manifest its run wrote", broken, [])
    registry = json.loads(core().files["docs/taskbook/v4.1/audit/card-registry.json"])
    rows = {r["id"]: {"status": r.get("status"), "historically_completed": r.get("historically_completed")}
            for r in registry if r["id"] in ("EXT-023", "EXT-024", "EXT-064", "EXT-029", "CORE-034", CARD)}
    expected = {card: {"status": "RETIRED", "historically_completed": card in ("EXT-029", "CORE-034")}
                for card in ("EXT-023", "EXT-024", "EXT-064", "EXT-029", "CORE-034")}
    checks.equal("yuki-core's registry retires EXT-023, 024 and 064 as never completed, and EXT-029 as completed",
                 {k: v for k, v in rows.items() if k != CARD}, expected)
    progress = (root / "docs/implementation-progress.md").read_text(encoding="utf-8")
    entry = next((part for part in progress.split("\n\n") if part.startswith(f"**{CARD}")), "")
    marked = all(c in entry for c in ("EXT-023", "EXT-024", "EXT-064", "EXT-029")) and "RETIRED" in entry \
        and not re.search(r"\d+\s*[／/]\s*68(?!\d)", entry)
    checks.check(f"the progress record's {CARD} entry retires the four cards and claims no new count", marked,
                 detail=entry[:600])
    evidence["retired-capabilities.json"]["cards"] = {
        "registry": rows, "source": "yuki-core docs/taskbook/v4.1/audit/card-registry.json, at the commit "
                                    "ci/v4/core-tools.lock.json pins",
        "scope": {"EXT-023": "withdrawn: the optional VM, launcher and snapshot codec were never accepted",
                  "EXT-024": "withdrawn: the real-VM replay of two identical calls was never accepted",
                  "EXT-064": "withdrawn: the VM ABI import was never started here",
                  "EXT-029": "kept: accepted against the model-native web_search replacement "
                             "(artifacts/EXT-029/01, artifacts/readiness/after-model-native-search.json); "
                             "Tavily is not developed"}}
    evidence["retired-capabilities.json"]["history"] = {
        "files": len(names), "sha256": digest, "broken_manifests": broken,
        "missing_members": {"pre_existing": absent, "count": len(absent),
                            "note": "listed by two old CI manifests and already absent at base f6e0a1e; kept as "
                                    "they are, and no check fails on them"}}


def removal(checks, root, files, evidence):
    present = sorted(path for path in REMOVED
                     if (root / path).exists() or any(n == path or n.startswith(path + "/") for n in files))
    checks.equal("every removed path is gone", present, [])
    retained = [n for n in files if not n.startswith(RECORDS)]
    named = hits(root, retained, tuple(REMOVED))
    checks.equal("no retained source, manifest, workflow or test still names a removed path", named, [])
    evidence["dependency-removal.json"].update(removed=REMOVED, still_present=present, still_named=named,
                                               records_may_name_them=list(RECORDS))


def search_policy(checks, root, evidence):
    """Cover the six retired definitions and their individual parameter combinations."""
    current = json.loads(core().files["docs/taskbook/main/audit/execution-cards.json"])[CARD]
    checks.equal("main reference", current["upstream"], "704dd0bb48d25cd2997aa7cb1deb61aa456221d8")
    module = root / "deploy/search/preflight.py"
    choose = runpy.run_path(str(module))["preflight"]
    profile = dict(protocol="responses", capabilities=["native_web_search"], api_key_env="MODEL_KEY")
    bridge = dict(protocol="anthropic_messages", capabilities=["native_web_search"], api_key_env="BRIDGE_KEY")
    catalog = dict(profiles={"main": profile, "aux": bridge},
                   routes={"chat_agent": "main", "plugin_agent_session": "aux"})
    keys = {"MODEL_KEY": "fixture", "BRIDGE_KEY": "fixture"}
    tests = {}

    def check(ident, label, doc, env, expected=None, route="chat_agent"):
        try:
            result = choose(doc, env, route)
        except ValueError as exc:
            result = str(exc)
        checks.equal(ident + " " + label, result, expected or "search_unavailable", "fresh-install")
        tests.setdefault(ident, {})[label] = result

    old = {**catalog, "search_backend": "tavily"}
    check("T2563", "external plugin", {**old, "profiles": {
        "main": {**profile, "search_mode": "bridge"}, "aux": {**bridge, "search_mode": "external"}}},
        {**keys, "WEB_MODE": "tavily"}, route="plugin_agent_session")
    check("T4885", "pending key", {**old, "profiles": {"main": {**profile, "search_mode": "external"}}},
          {"WEB_MODE": "tavily"})
    check("T4886", "explicit backend even with native support", old, keys)
    check("T4248", "request for seven sources cannot dispatch", {**old, "search": {"max_results": 7}}, keys)
    for source in ("catalog", "environment"):
        for mode in (None, "external"):
            active = {**profile, "search_mode": mode} if mode else profile
            doc = {**catalog, "profiles": {"main": active}}
            env = keys.copy()
            if source == "catalog":
                doc["search_backend"] = "tavily"
            else:
                env["WEB_SEARCH_BACKEND"] = "tavily"
            label = source + "/" + (mode or "default")
            check("T2966", label, doc, {**env, "TAVILY_API_KEY": "unused"})
            check("T4894", label, doc, env)
    checks.equal("six definitions on the current card", sorted(tests), sorted(current["test_definitions"]))
    model = {"mode": "bridge", "protocol": bridge["protocol"]}
    for selected in ("", "unused"):
        env = {**keys, "TAVILY_API_KEY": selected}
        check("model", "independent/" + str(bool(selected)), {**catalog, "search_connection": "aux"}, env, model)
    check("model", "unavailable protocol", {**catalog, "profiles": {
        "main": {**profile, "protocol": "chat_completions"}}}, keys)
    check("model", "missing declared capability", {**catalog, "profiles": {
        "main": {**profile, "capabilities": []}}}, keys)
    check("model", "missing own key", {**catalog, "search_connection": "aux"}, {"MODEL_KEY": "fixture"})
    check("model", "legacy mixed backend", {**catalog, "search": {"mode": "both"}}, keys)
    check("model", "mixed native modes", {**catalog, "profiles": {
        "main": {**profile, "search_mode": "both", "search_connection": "aux"}, "aux": bridge}},
        keys, {**model, "mode": "both", "inline_protocol": profile["protocol"]})
    owner = root / "deploy/search/model-native.example.toml"
    for valid in (True, False):
        env = {"YUKI_NATIVE_SEARCH_KEY": "fixture" if valid else "", "TAVILY_API_KEY": "unused"}
        probe = subprocess.run([sys.executable, "-I", "-B", module, owner], capture_output=True, env=env)
        checks.equal("owner preflight return code " + str(valid), probe.returncode, 0 if valid else 1)
        result = json.loads(probe.stdout)
        checks.equal("owner preflight output " + str(valid), result if valid else result.get("error"),
                     {"mode": "bridge", "protocol": "openai_responses"} if valid else "search_unavailable")
    reader = tomllib.loads((root / "plugins/web-fetch/plugin-read-webpage.toml").read_text())
    checks.equal("direct page reader remains installed", [t["name"] for t in reader["tools"]], ["read_webpage"])
    evidence["retired-capabilities.json"]["search"] = {
        "baseline": current["upstream"], "routes": tests,
        "scope": "offline configuration decisions only; runtime provider, usage and billing belong to CORE-065"}


def run(root, output):
    checks = Checks()
    files = listing(root)
    evidence = {"retired-capabilities.json": {"card": CARD},
                "legacy-code-readonly.json": {"card": CARD, "owners": [
                    {"owner": "Code candidate runs of EXT-023 and EXT-024 (retired)", "disposition": "legacy-readonly",
                     "reader": READER, "executable_importer": None,
                     "format": "each run folder: wire.jsonl frames {direction, frame, forwarded}, result.json, "
                               "after.json, model.json, binding.json, native-feed-ack.json, before[-N].json with "
                               "its cut file, and the manifest.json its run wrote there or in a parent folder",
                     "returns": "operations; children from the Host's receipts and recovery projection, with "
                                "attempts, created children, ACKs sent, ACKs accepted and refusals apart; "
                                "deliveries and paid attempts by their source and watermark; each manifest member "
                                "accounted for; never a script, an argument, a result, an output or snapshot bytes; "
                                "nothing of a forgotten run but its operation; a malformed run as its file, line and "
                                "error type"},
                    {"owner": "yuki-core's Code rows (operations, host_calls, code_parents, code_snapshots, "
                              "code_children; reader 63, migration 0064)",
                     "disposition": "legacy-readonly in yuki-core", "reader": "pending: CORE-042's history reader "
                     "(wave 10); CORE-063 proves the rows read back and erase", "executable_importer": None,
                     "format": "not decoded here: K14, each owner imports its own"},
                    {"owner": "Tavily", "disposition": "no holder in this repository",
                     "reader": None, "executable_importer": None,
                     "format": "this repository never had a Tavily plugin, unit or install recipe; search.begin/"
                               "finish/status receipts and search_backend settings are yuki-core's, for EXT-041 "
                               "to classify by owner"}]},
                "dependency-removal.json": {"card": CARD}}
    places = sorted({(str(p), name) for name, p in [
        ("{output}", output), ("{output}", output.resolve()), ("{repo}", root), ("{repo}", root.resolve()),
        ("{home}", Path.home())]}, key=lambda pair: -len(pair[0]))
    imported = None
    try:
        with checks.judged("the fresh install", "fresh-install"):
            fresh_install(checks, root, files, evidence)
        with checks.judged("the main search retirement cases", "fresh-install"):
            search_policy(checks, root, evidence)
        record, snapshot = forgotten_record()
        cases, reader, fidelity = {}, None, {}
        with checks.judged("the old Code receipts could be read", "unknown-import"):
            cases = receipt_cases(root, files)
            checks.equal("the 16 old Code wire journals are found", len(cases), 16, "unknown-import")
        with checks.judged("the kept reader could be loaded", "unknown-import"):
            reader = load_reader(root)
        with tempfile.TemporaryDirectory(prefix="ext074-runs-") as tree:
            folders = {}
            with checks.judged("the old run folders could be written out", "unknown-import"):
                folders = materialize(root, cases, tree)
            cases["synthetic/forgotten"] = {"files": record, "manifest": None, "manifest_file": None}
            with checks.judged("the import through the kept reader", "unknown-import"):
                imported = import_receipts(root, cases, folders)
                unknown_import(checks, cases, imported, evidence)
            for label, item in (("script output", lambda: script_output(checks, reader, record)),
                                ("host children", lambda: host_children(checks, reader, cases, imported)),
                                ("dated records", lambda: dated_records(checks, cases, imported)),
                                ("manifest members", lambda: manifest_members(checks, reader, root, cases)),
                                ("malformed runs", lambda: malformed(checks, root, reader, record, folders,
                                                                     imported, cases))):
                with checks.judged(f"the kept reader's {label}", "unknown-import"):
                    if reader is None or imported is None:
                        raise RuntimeError("the reader or its import is not there to judge")
                    fidelity[label] = item()
            evidence["legacy-code-readonly.json"]["fidelity"] = fidelity
        with checks.judged("the forgotten result", "forgotten-result"):
            forgotten_result(checks, root, files, record, snapshot,
                             imported or {"reports": {}, "violations": []}, reader, cases, evidence)
        with checks.judged("the history"):
            history(checks, root, files, evidence)
        with checks.judged("the removal"):
            removal(checks, root, files, evidence)
    finally:
        for name, value in evidence.items():
            write(output, name, value, places)
        write(output, "assertions.json", checks.rows, places)
        write(output, "v4-delta-assertions.json", {
            clause: {"requirement": text_, "checks": [r for r in checks.rows if r.get("k00") == clause]}
            for clause, text_ in K00.items()}, places)
    failed = checks.failures()
    if failed:
        raise AssertionError(f"{len(failed)} of {len(checks.rows)} checks failed: " + "; ".join(failed))
    return "retirement-receipt.json", {
        "status": "PASS", "card": CARD, "checks": len(checks.rows),
        "k00": {clause: sum(1 for r in checks.rows if r.get("k00") == clause) for clause in K00},
        "imported": len(imported["reports"]) if imported else 0, "evidence": sorted(evidence)}
