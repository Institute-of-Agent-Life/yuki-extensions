"""EXT-073 Phase 0: verify the Python backend packages and the connector, every
cache they use is inside K16, and the four Phase 0 cards' footprints merge into one calibration proposal.

The path is ci/v4/language_runner.py. Python wheels come from a hash-locked build environment; the template's
worker, on the published Python SDK 1.4, is checked over real stdio against the SDK's own peer: the handshake in
both directions, every deny fault in both directions, and a restart after either side dies. The legacy dist checks
use isolated fixtures. No front end is built or shipped. Each stage runs
between yuki-core's K16 observations (budget.stage, at the commit ci/v4/core-tools.lock.json pins) in a place of
its own under the controlled TMPDIR, its environment checked against the policy's controlled roots and the
platform's default cache places audited before and after it. The fixtures feed the same path what the card says
it must refuse."""

import asyncio
import copy
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import types
import uuid
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ci/v4"))
from case_kit import Checks, blob, core, held_slot, write  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
CARD = "EXT-073"
TEMPLATE = "templates/python-plugin"
FRONTEND = "plugins/admin-web/frontend"
CONNECTOR = "packages/yuki-agent-connector"
HANDBOOK = "handbook"
DISTRIBUTIONS = (TEMPLATE, CONNECTOR, HANDBOOK)
RELEASE_LOCK = "compat/stable-1.4/source.lock.json"
SDK_WHEEL = "compat/stable-1.4/yuki_plugin_sdk-1.4.0-py3-none-any.whl"
HANDSHAKE = "compat/stable-1.4/handshake.ndjson"
RECEIPTS = "ci/v4/phase0-receipts.json"
# The binding the 1.4 release made its language-neutral transcript, sdk/handshake.ndjson, with.
FIXTURE_BINDING = {"namespace": "fixture.plugin", "manifest_revision": "fixture-r1", "grants": [], "declarations": []}
# What the admin-web sources build.
DIST_FILES = ["index.html", "main.js", "status.js"]
K00 = {
    "real-worker": "a missing real Python worker is refused: one the unit's own wheel does not hold, or a stand-in "
                   "from another package",
    "sdk-hash": "a wrong SDK hash is refused",
    "stdio-log": "stdio mixed with logs is refused",
    "node-server": "a Node program standing in for the Python server turns the case red",
    "stale-dist": "a static dist older than its source turns the case red",
    "escape": "node_modules, a venv or a cache outside the controlled roots turns the case red",
    "leftover": "dependencies left after packaging turn the case red",
    "soft-guidance": "a soft category over its reference while the host total is within K16 does not FAIL",
    "desktop-total": "Desktop artifacts in another repository still count in the three-repository total",
    "download": "an unaccounted Electron or Playwright download turns the case red",
}
EVIDENCE = ("polyglot-template-parity.json", "language-locks.json", "cache-root-audit.json",
            "phase0-calibration.json", "server-package-contents.json", "server-runtime-allowlist.json")
# What the stage boundary does not cover, stated in the cache root audit so no run reads as claiming it.
RESIDUALS = (
    "On hjw, yuki-core's ci/windows.py names the run's folder runs/<lease token> and hands the run "
    "YUKI_CORE_TOOLS_DIR=runs/<token>/.yuki-core-tools. A place gives its children no variable that holds the token, "
    "but the checkout and the output lie in that folder, so a child's working folder and the paths it is handed "
    "still name it. yuki-core owns the fix: a run folder named apart from the token. Its --linux-arm64 runner, for "
    "the Mac's Docker Linux that is now the merge gate, has not landed; whether it keeps that layout is yuki-core's.",
    "A process that a stage's child moves out of its process group, by setsid or a daemon's double fork, is not the "
    "stage's to end: the place names it, as a process whose command line names the place, and ends nothing for it.",
    "npm makes its cache folder as it loads its configuration: an npmrc that moves the cache outside the controlled "
    "roots leaves an empty folder there before npm_dirs() refuses it.",
    "A child that ignores HOME and its cache variables and writes to an absolute path elsewhere is not observed.",
)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(text):
    """A JSON value as one canonical line, so two transcripts compare by meaning, not by key order."""
    return json.dumps(json.loads(text), sort_keys=True, separators=(",", ":"))


def refusal(lr, action):
    """("refused", why) when the path refuses, ("accepted", value) when it does not."""
    try:
        return "accepted", action()
    except lr.Refused as error:
        return "refused", str(error)


def attempt(action):
    """(value, None), or (None, why) when what a fixture needs cannot be had: its checks still run, and fail."""
    try:
        return action(), None
    except Exception as error:  # the fixture's checks name what could not be had and why
        return None, f"{type(error).__name__}: {error}"


def shown(outcomes):
    return {name: list(o) if o[0] == "refused" else ["accepted"] for name, o in outcomes.items()}


# ---------------------------------------------------------------- locks


def probe_toolchains(ctx, env):
    """The toolchains the run finds on env's PATH, probed as the run's first look at them probes them: in a place of
    their own, as its children."""
    place = ctx.place("toolchains", env=env)
    try:
        return place.toolchains()
    finally:
        place.reclaim()


def locks_section(checks, ctx):
    lr, root = ctx.lr, ctx.root
    lock = ctx.lock = lr.load_lock()
    found = ctx.toolchains = probe_toolchains(ctx, ctx.env)
    checks.check("the toolchains this run finds are the versions the language lock pins: CPython 3.12, uv, and "
                 "Node with its npm", all(t["version"] == t["locked"] for t in found.values()) and
                 set(found) == {"python", "uv", "node", "npm"},
                 detail=found, observed={name: t["version"] for name, t in found.items()})
    checks.check("uv, Node and npm are each approved by the very file this run found, as the language lock approves "
                 "them for this platform, never by a version string", all(
                     found.get(name, {}).get("approved") is True for name in ("uv", "node", "npm")), "node-server",
                 detail={name: {k: found.get(name, {}).get(k) for k in ("real", "sha256", "approved", "approved_by")}
                         for name in ("uv", "node", "npm")})
    release = json.loads(blob(root, RELEASE_LOCK))
    sdk = ctx.sdk = lr.sdk_check(root / TEMPLATE, lock)
    checks.equal("the template's SDK wheel is the plugin-base-v1.4.0 release's python-sdk asset, by SHA-256",
                 sdk["sha256"], release["assets"]["python-sdk"]["sha256"], "sdk-hash")
    checks.equal("the template's uv.lock pins that same wheel", sdk["uv_lock_sha256"], sdk["sha256"], "sdk-hash")
    checks.equal("the language-neutral handshake transcript is the one the 1.4 support bundle lists",
                 sha(blob(root, HANDSHAKE)), lock["sdk"]["handshake"]["sha256"])
    closure = lr.build_closure(lock)
    tooling = json.loads(blob(root, "ci/tooling.lock.json"))["packages"]
    checks.check("the Python build environment is the hatchling closure ci/tooling.lock.json pins, each package by "
                 "SHA-256", closure and all(tooling[name]["sha256"] == pin["sha256"] for name, pin in closure.items())
                 and "hatchling" in closure, detail=closure)
    npm_lock = json.loads(blob(root, FRONTEND + "/package-lock.json"))
    packages = {path: entry for path, entry in npm_lock["packages"].items() if path}
    desktop = json.loads(blob(root, "compat/desktop/source.lock"))["typescript"]
    checks.check("the language lock approves the Node it runs by this host's registered toolchain path or by its "
                 "SHA-256, and npm by the npm-cli.js beside it",
                 all(found[name].get("approved") is True for name in ("node", "npm")), "node-server",
                 detail={name: found[name] for name in ("node", "npm")},
                 observed={name: found[name].get("approved_by") for name in ("node", "npm")})
    checks.check("the static front end's npm lock holds TypeScript alone, at the version and registry integrity "
                 "Yuki-Desktop's lock pins", list(packages) == ["node_modules/typescript"] and
                 {k: packages["node_modules/typescript"].get(k) for k in ("version", "integrity")} ==
                 {"version": desktop["version"], "integrity": desktop["integrity"]}, detail=packages)
    ctx.evidence["language-locks.json"] = {
        "card": CARD, "lock": lock, "toolchains": found, "sdk": sdk,
        "build_closure": closure,
        "template_lock": {"uv.lock": sha(blob(root, TEMPLATE + "/uv.lock")),
                          "pyproject.toml": sha(blob(root, TEMPLATE + "/pyproject.toml"))},
        "connector_lock": {"uv.lock": sha(blob(root, CONNECTOR + "/uv.lock")),
                           "pyproject.toml": sha(blob(root, CONNECTOR + "/pyproject.toml"))},
        "frontend_lock": {"package-lock.json": sha(blob(root, FRONTEND + "/package-lock.json")),
                          "packages": packages}}


# ---------------------------------------------------------------- the real stages


def python_stage(ctx):
    """The Python units' wheels from one locked build environment, and the template's worker installed from its wheel
    and the SDK wheel by hash and checked over stdio."""
    lr, root = ctx.lr, ctx.root

    def work(place):
        build = lr.build_env(place.work / "build-env", place, ctx.lock)
        held = installed(place, build)
        wheels = {unit: lr.python_wheel(root / unit, place.work / "dist" / unit, place, ctx.lock, build_python=build)
                  for unit in DISTRIBUTIONS}
        import release_inputs
        reviewed = {unit: release_inputs.verify(root / unit, wheels[unit]["wheel"])
                    for unit in (HANDBOOK, CONNECTOR)}
        smoke = lr.install_check(root / HANDBOOK, wheels[HANDBOOK]["wheel"], place.work / "handbook-env",
                                 place, ctx.lock, ["-c", "from yuki import handbook as h; "
                                  "assert '原生' in h.page('web-search').body; "
                                  "assert '4.2.1' in h.page('changelog').body; print(len(h.pages()))"])
        if smoke["exit_code"] or smoke["stdout"].strip() != "79":
            raise lr.Refused("installed handbook unreadable: " + str(smoke))
        worker = lr.worker(root / TEMPLATE, wheels[TEMPLATE]["wheel"], place.work / "run-env", place, ctx.lock)
        place.observe("wheels built, worker installed")
        wire = lr.verify_stdio(worker, place, place.work)
        parity = lr.verify_stdio(worker, place, place.work, binding=FIXTURE_BINDING)
        packages = ctx.output / "packages"
        for unit, built in wheels.items():
            keep(ctx, packages, unit, {built[kind].name: built[kind] for kind in ("wheel", "sdist")})
        return {"release_inputs": reviewed, "handbook": smoke, "wheels": {unit: {kind: {"name": built[kind].name, "sha256": sha(built[kind].read_bytes())}
                                  for kind in ("wheel", "sdist")} for unit, built in wheels.items()},
                "worker": worker.describe(), "wire": wire, "parity": parity, "build_env": str(build),
                "build_env_packages": held,
                "connector_wheel": str(packages / CONNECTOR / wheels[CONNECTOR]["wheel"].name)}
    return lr.run_stage(ctx.budget, ctx.policy, ctx.place("python", scope=DISTRIBUTIONS), work, ctx.meter,
                        category="python_build", planned=ctx.lock["planned_bytes"]["python"])


def connector_stage(ctx, wheel):
    """The connector's wheel, as the Python stage built it, installed alone with its locked dependencies by hash and
    started: the card keeps the Python 3.12 connector installable on its own."""
    lr = ctx.lr

    def work(place):
        done = lr.install_check(ctx.root / CONNECTOR, wheel, place.work / "connector-env", place, ctx.lock,
                                ["-m", "yuki_agent_connector", "--version"])
        place.observe("connector installed")
        return done
    return lr.run_stage(ctx.budget, ctx.policy, ctx.place("python-connector", scope=(CONNECTOR,)), work, ctx.meter,
                        category="python_build", planned=ctx.lock["planned_bytes"]["python-connector"])


def keep(ctx, package_root, name, items):
    """items, by the name each keeps, copied into package_root/name, the run's final packages, by the runner's
    packaging step, which scans the whole package root once they are there."""
    return ctx.lr.package(package_root, name, items)


def installed(place, python):
    """The packages an environment holds, by normalised name, with their versions, as uv lists them."""
    done = place.run(["uv", "pip", "list", "--python", python, "--format", "json"], place.work)
    return {normalised(p["name"]): p["version"] for p in json.loads(done["stdout"])}


def normalised(name):
    return name.lower().replace("_", "-").replace(".", "-")


def closure_problems(held, closure):
    """How an environment's packages differ from the build closure the lock pins, by name and version."""
    want = {normalised(name): pin["version"] for name, pin in closure.items()}
    return ([f"{name} {held[name]} is installed but not in the closure" for name in sorted(set(held) - set(want))] +
            [f"{name} {want[name]} is in the closure but not installed" for name in sorted(set(want) - set(held))] +
            [f"{name} is {held[name]}, not the closure's {want[name]}" for name in sorted(set(want) & set(held))
             if held[name] != want[name]])


def stage_checks(checks, ctx, name, record, value):
    checks.check(f"the {name} stage passes K16 by its one verdict: every observation of the host, its own marks "
                 "included, within H, nothing missing, its record valid", record["verdict"]["status"] == "pass",
                 detail={"verdict": record["verdict"]["problems"],
                         **{k: record.get(k) for k in ("peak_observed", "sampler_peak_observed", "status")}},
                 observed={k: record.get(k) for k in ("pre_stage", "peak_observed", "sampler_peak_observed",
                                                      "post_stage", "post_cleanup")})
    rows = [o.get("bytes") for o in record.get("observations") or []] + \
        [row.get("host") for row in record.get("categories") or []]
    checks.check(f"the {name} stage publishes as its peak_observed the largest of every observation it recorded, its "
                 "own marks included", bool(rows) and None not in rows and record.get("peak_observed") == max(rows),
                 detail={"peak_observed": record.get("peak_observed"), "largest_row": max(
                     (r for r in rows if isinstance(r, int)), default=None)})
    checks.check(f"the {name} stage's place is gone after it, and its build environments with it",
                 record["place"]["reclaimed"] and not Path(record["place"]["work"]).exists(),
                 detail=record["place"])
    checks.equal(f"the {name} stage wrote nothing to a default cache place outside the controlled roots",
                 record["escapes"], [], "escape")
    checks.equal(f"the {name} stage left nothing new in the repository's units", record["residue"], [], "escape")
    checks.check(f"every command of the {name} stage left no process of its group behind",
                 bool(record["place"]["commands"]) and all(c["group_empty"] for c in record["place"]["commands"]),
                 detail=[c for c in record["place"]["commands"] if not c["group_empty"]])
    checks.equal(f"no process the {name} stage started, Node above all, is still running once its work is done",
                 record["place"]["left_running"], [], "node-server")
    checks.check(f"the {name} stage's verdict follows H alone; a soft category over its reference is a warning",
                 record["verdict"]["status"] == "pass", "soft-guidance", detail=record["verdict"],
                 observed=record["verdict"]["soft"])
    if value is None:
        checks.check(f"the {name} stage's work returned its result", False, detail=record.get("problems"))


def python_checks(checks, ctx, value):
    held, closure = value["build_env_packages"], ctx.lr.build_closure(ctx.lock)
    problems = closure_problems(held, closure)
    checks.check("the Python build environment holds the hatchling closure ci/tooling.lock.json pins and nothing "
                 "else, each package at its pinned version, as uv lists what is installed", bool(held) and
                 not problems, detail={"problems": problems, "installed": held}, observed=held)
    wire = value["wire"]
    checks.check("the template's worker is CPython 3.12 from the run environment, started by the unit's own console "
                 "script", wire["executable"]["implementation"] == "cpython" and
                 wire["executable"]["version"].startswith("3.12.") and wire["executable"]["same_as_run_env"],
                 "real-worker", detail=wire["executable"], observed=value["worker"])
    checks.check("the worker and the SDK's own peer each initiate and agree on the same handshake",
                 wire["normal"]["agreed"] and wire["normal"]["receipt_matches"], detail=wire["normal"])
    checks.check("every deny fault is answered with its error code in both directions",
                 all(all(case["code"] == case["expected"] for case in cases.values()) and len(cases) == 6
                     for cases in wire["deny"].values()) and set(wire["deny"]) == {"worker", "host"},
                 detail=wire["deny"])
    restart = wire["restart"]
    checks.check("a restart in both directions: when either side dies mid-handshake the other exits non-zero with its "
                 "request pending, and a fresh pair agrees as before",
                 set(restart) == {"worker_killed", "host_killed"} and
                 all(r["survivor_exit"] not in (0, None) and r["pending_reported"] and r["fresh_agreement_same"]
                     for r in restart.values()), detail=restart)
    reference = blob(ctx.root, HANDSHAKE).decode().splitlines()
    parity = value["parity"]
    lines = [canonical(parity["normal"]["worker_request"]), canonical(json.dumps(
        {"jsonrpc": "2.0", "id": 1, "result": parity["normal"]["agreement"]}))]
    checks.equal("with the release's fixture binding the template's initialize request and the agreement are the 1.4 "
                 "release's language-neutral transcript, line for line", lines, [canonical(line) for line in reference])
    ctx.evidence["polyglot-template-parity.json"] = {
        "card": CARD, "python": {"worker": value["worker"], "executable": wire["executable"],
                                 "normal": wire["normal"], "deny": wire["deny"], "restart": restart,
                                 "fixture_binding": FIXTURE_BINDING, "fixture_transcript": lines},
        "reference": {"path": HANDSHAKE, "sha256": sha(blob(ctx.root, HANDSHAKE)),
                      "source": ctx.lock["sdk"]["handshake"]["source"]},
        "rust": {"status": "not_run", "why": "this card builds no Rust; the reference is the transcript the 1.4 "
                                             "release ships for both SDKs"},
        "wheels": value["wheels"]}


def connector_checks(checks, ctx, value):
    version = "0.10.14"
    checks.check("the connector's wheel, built by the same path, installs alone from its own lock and starts",
                 value["exit_code"] == 0 and value["stdout"].strip() == version, detail=value)
    ctx.evidence["polyglot-template-parity.json"]["connector"] = value


def server_packages(checks, ctx):
    """Account for the two backend distributions, including archive members."""
    packages = ctx.output / "packages"
    expected = {f"{unit}/{entry['name']}": entry["sha256"]
                for unit in DISTRIBUTIONS for entry in ctx.python["wheels"][unit].values()}
    checks.equal("all backend units ship a wheel and source archive", len(expected), 6)

    def inspect(folder):
        observed = {}
        for path in sorted(folder.rglob("*")):
            name = path.relative_to(folder).as_posix()
            if path.is_symlink():
                raise ctx.lr.Refused("linked package entry " + name)
            if path.is_dir():
                continue
            if name not in expected or sha(path.read_bytes()) != expected[name]:
                raise ctx.lr.Refused("unexpected backend package " + name)
            if name.endswith(".whl"):
                with zipfile.ZipFile(path) as archive:
                    contents = archive.namelist()
            else:
                with tarfile.open(path, "r:gz") as archive:
                    contents = archive.getnames()
            for item in contents:
                parts = Path(item).parts
                if (Path(item).is_absolute() or ".." in parts or
                        {"admin-web", "admin-web-frontend", "node_modules", "package.json", "node", "node.exe"}
                        .intersection(parts) or item.endswith((".js", ".mjs", ".cjs"))):
                    raise ctx.lr.Refused("web runtime in backend " + item)
            observed[name] = {"sha256": expected[name], "members": sorted(contents)}
        if observed.keys() != expected.keys():
            raise ctx.lr.Refused("incomplete server package")
        return observed

    observed = inspect(packages)
    import release_inputs
    with tempfile.TemporaryDirectory(dir=ctx.env["TMPDIR"]) as tmp:
        for unit in (HANDBOOK, CONNECTOR):
            wheel = packages / unit / ctx.python["wheels"][unit]["wheel"]["name"]
            release_inputs.rejection_cases(checks, ctx.root / unit, wheel, Path(tmp))
        for rel in ("admin-web/dist/index.html", "node_modules/server/package.json", "bin/node"):
            root = Path(tmp) / rel.split("/")[0]
            shutil.copytree(packages, root)
            extra = root / rel
            extra.parent.mkdir(parents=True, exist_ok=True)
            extra.write_bytes(b"unwanted")
            state, reason = refusal(ctx.lr, lambda: inspect(root))
            checks.check("backend refuses " + rel, state == "refused" and rel in reason, "node-server")
    ctx.evidence["server-package-contents.json"] = {"card": CARD, "packages": observed,
                                                     "sources": ctx.python["release_inputs"],
                                                     "installed_handbook": ctx.python["handbook"]}


# ---------------------------------------------------------------- fixtures


def template_copy(ctx, base, name, edit=None):
    """A copy of the template with the SDK wheel at the place its uv source names, as in the repository, changed by
    edit; the unit's folder."""
    repo = base / name
    unit = repo / TEMPLATE
    shutil.copytree(ctx.root / TEMPLATE, unit, ignore=shutil.ignore_patterns("._*", "__pycache__", ".venv"))
    (repo / SDK_WHEEL).parent.mkdir(parents=True)
    shutil.copy2(ctx.root / SDK_WHEEL, repo / SDK_WHEEL)
    if edit:
        edit(unit, repo)
    return unit


def variant(ctx, place, build, base, name, edit, binding=None):
    """The template changed by edit, taken through the path the real one takes: its SDK checked, its wheel built,
    its worker installed by hash and checked over stdio."""
    lr = ctx.lr
    unit = template_copy(ctx, base, name, edit)

    def path():
        wheel = lr.python_wheel(unit, unit.parent / "dist", place, ctx.lock, build_python=build)
        worker = lr.worker(unit, wheel["wheel"], unit.parent / "run-env", place, ctx.lock)
        return lr.verify_stdio(worker, place, unit.parent, binding=binding)
    return refusal(lr, path)


def script(target):
    """An edit pointing the template's console script at target."""
    def edit(unit, repo):
        text = (unit / "pyproject.toml").read_text(encoding="utf-8")
        old = 'yuki-plugin-template = "yuki_plugin_template.__main__:main"'
        assert old in text, "the template's console script moved; the fixture must follow it"
        (unit / "pyproject.toml").write_text(text.replace(old, f'yuki-plugin-template = "{target}"'), encoding="utf-8")
    return edit


def module(name, source, target=None):
    """An edit adding a module to the template's package and pointing the console script at its main."""
    def edit(unit, repo):
        (unit / "src/yuki_plugin_template" / f"{name}.py").write_text(source, encoding="utf-8")
        script(target or f"yuki_plugin_template.{name}:main")(unit, repo)
    return edit


def remove(relative):
    def edit(unit, repo):
        (unit / relative).unlink()
    return edit


def tamper_sdk(unit, repo):
    wheel = repo / SDK_WHEEL
    wheel.write_bytes(wheel.read_bytes() + b"\0")


def rezip_sdk(unit, repo):
    """The SDK wheel changed by its zip comment alone, every member as the release's, and uv.lock relocked to the
    changed wheel's hash: only the release's digest tells it apart."""
    wheel = repo / SDK_WHEEL
    pin = json.loads(blob(ROOT, RELEASE_LOCK))["assets"]["python-sdk"]["sha256"]
    with zipfile.ZipFile(wheel, "a") as archive:
        archive.comment = b"ext-073 fixture: members unchanged"
    text = (unit / "uv.lock").read_text(encoding="utf-8")
    assert pin in text, "the template's uv.lock no longer names the release's SDK hash"
    (unit / "uv.lock").write_text(text.replace(pin, sha(wheel.read_bytes())), encoding="utf-8")


def relock_sdk(unit, repo):
    """uv.lock naming another hash for the SDK wheel than the release pins."""
    text = (unit / "uv.lock").read_text(encoding="utf-8")
    pin = json.loads(blob(ROOT, RELEASE_LOCK))["assets"]["python-sdk"]["sha256"]
    assert pin in text, "the template's uv.lock no longer names the release's SDK hash"
    (unit / "uv.lock").write_text(text.replace(pin, "0" * 64), encoding="utf-8")


# A worker that writes a log line on the frames channel before the handshake, as print() would without the
# template's redirect.
LOG_FIRST = ("import os\nfrom yuki_plugin_template.__main__ import main as run\n\n\ndef main():\n"
             "    os.write(1, b'yuki-plugin-template starting\\n')\n    run()\n")
JSON_LOG_FIRST = ("import os\nfrom yuki_plugin_template.__main__ import main as run\n\n\ndef main():\n"
                  "    os.write(1, b'{\"level\": \"info\", \"message\": \"starting\"}\\n')\n    run()\n")
# A worker that logs on the frames channel once the handshake is over.
LOG_AFTER = ("import os\nfrom yuki_plugin_template.__main__ import main as run\n\n\ndef main():\n"
             "    frames = os.dup(1)\n    run()\n    os.write(frames, b'yuki-plugin-template done\\n')\n")
# Diagnostics on stderr, where the template sends them: a plain line and a JSON log line, before the handshake.
DIAGNOSTIC = ("import os\nfrom yuki_plugin_template.__main__ import main as run\n\n\ndef main():\n"
              "    os.write(2, b'yuki-plugin-template: starting\\n')\n"
              "    os.write(2, b'{\"level\": \"info\", \"message\": \"starting\"}\\n')\n    run()\n")
# Diagnostics on stderr longer than a pipe holds, 512 KiB of them before the first frame: the template's stderr is
# for diagnostics, so a side that does not read it as it is written stalls the worker.
LOUD_STDERR = ("import sys\nfrom yuki_plugin_template.__main__ import main as run\n\n\ndef main():\n"
               "    sys.stderr.write('diagnostic ' * 47663 + '\\n')\n    sys.stderr.flush()\n    run()\n")
# A worker that starts a helper in its own process group, which outlives the worker; the helper names MARKER.
SPAWNER = ("import subprocess\nimport sys\nfrom yuki_plugin_template.__main__ import main as run\n\n"
           "MARKER = {marker!r}\n\n\ndef main():\n"
           "    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', MARKER])\n    run()\n")
# A worker whose third start, the fresh pair after the first restart, hands the process to Node.
RESTART_NODE = ("import os\nimport pathlib\nimport sys\nfrom yuki_plugin_template.__main__ import main as run\n\n"
                "PROGRAM = {program!r}\n\n\ndef main():\n"
                "    starts = pathlib.Path(sys.argv[1]).with_name('starts')\n"
                "    count = int(starts.read_text()) + 1 if starts.exists() else 1\n"
                "    starts.write_text(str(count))\n"
                "    if count >= 3:\n"
                "        os.execvp('node', ['node', '-e', PROGRAM])\n"
                "    run()\n")
# The console script handing the process to Node, whose program writes the initialize request the template would.
NODE = ("import os\nimport sys\n\nREQUEST = {request!r}\n\n\ndef main():\n"
        "    program = ('process.stdout.write(' + REQUEST + ' + \"\\\\n\");'\n"
        "               'process.stdin.on(\"data\", () => {{}});'\n"
        "               'process.stdin.on(\"end\", () => process.exit(0));')\n"
        "    os.execvp('node', ['node', '-e', program, *sys.argv[1:]])\n")


# What a stage's child is given for its home, its XDG roots and its npm and pip configuration.
SEEN_KEYS = ('["HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", '
             '"npm_config_userconfig", "npm_config_globalconfig", "PIP_CONFIG_FILE"]')
SEEN = f"import json, os; print(json.dumps({{k: os.environ.get(k) for k in {SEEN_KEYS}}}))"
# Where each tool puts its download when its cache variable is not honoured, as the tool computes it from HOME and
# XDG_CACHE_HOME: written here apart from language_runner.default_places(), so the audit is not checked against
# its own list. The child writes there and prints the folder.
TOOLS_LANDING = ("Playwright", "Electron", "electron-builder", "the legacy electron-download cache")
LANDING = """import os, pathlib, sys
home = pathlib.Path(os.environ["HOME"])
cache = pathlib.Path(os.environ.get("XDG_CACHE_HOME") or home / ".cache")
mac = sys.platform == "darwin"
landing = {"Playwright": home / "Library/Caches/ms-playwright" if mac else cache / "ms-playwright",
           "Electron": home / "Library/Caches/electron" if mac else cache / "electron",
           "electron-builder": home / "Library/Caches/electron-builder" if mac else cache / "electron-builder",
           "the legacy electron-download cache": home / ".electron"}[sys.argv[1]] / "fixture-download"
landing.mkdir(parents=True)
(landing / "payload").write_bytes(b"0" * 4096)
print(landing)
"""


def worker_fixtures(checks, ctx, place, base):
    def compute():
        lr = ctx.lr
        build = lr.build_env(place.work / "build-env", place, ctx.lock)
        request = json.dumps(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "versions": {"min": {"major": 1, "minor": 0}, "max": {"major": 1, "minor": 0}},
            "required_features": ["initialize"], "manifest_revision": "template-r1", "declarations": [],
            "optional_features": []}}, separators=(",", ":")))
        cases = {
            "unchanged": None,
            "worker module missing": remove("src/yuki_plugin_template/__main__.py"),
            "no console script for the program": script("yuki_plugin_template.absent:main"),
            "the SDK's own peer as the worker": script("yuki_plugin_sdk.peer:main"),
            "SDK wheel tampered": tamper_sdk,
            "uv.lock pins another SDK hash": relock_sdk,
            "the SDK wheel's zip comment changed, uv.lock relocked to it": rezip_sdk,
            "a log line before the handshake": module("loud", LOG_FIRST),
            "a JSON log line before the handshake": module("loud", JSON_LOG_FIRST),
            "a log line after the handshake": module("loud", LOG_AFTER),
            "Node behind the console script": module("standin", NODE.format(request=request)),
            "diagnostics on stderr, a plain line and a JSON log line": module("diagnostic", DIAGNOSTIC),
            "Node behind the console script once the worker restarts": module("restarts", RESTART_NODE.format(
                program="process.stdout.write(" + request + " + '\\n'); process.stdin.on('data', () => {}); "
                        "process.stdin.on('end', () => process.exit(0));")),
            "512 KiB of diagnostics on stderr before the first frame": module("loudstderr", LOUD_STDERR),
            "a helper of the worker's own left running in its group": module("spawner", SPAWNER.format(
                marker=marker)),
        }
        found = {name: variant(ctx, place, build, base / "workers", f"case-{index}", edit)
                 for index, (name, edit) in enumerate(cases.items())}
        rezipped = list(cases).index("the SDK wheel's zip comment changed, uv.lock relocked to it")
        installs["rezipped"] = (base / "workers" / f"case-{rezipped}" / TEMPLATE).parent.joinpath("run-env").exists()
        installs["helpers left running"] = [line for line in ps() if marker in line]
        return found
    installs = {}
    marker = f"ext073-helper-{uuid.uuid4().hex[:8]}"
    try:
        outcomes, error = attempt(compute)
    finally:
        kill_marked(marker)
    outcomes = outcomes or {}
    seen = shown(outcomes) or error

    def refused(name, *words):
        state, why = outcomes.get(name, ("not run", error))
        return state == "refused" and all(word.lower() in str(why).lower() for word in words)
    checks.check("the unchanged template goes through the same fixture path and is accepted",
                 outcomes.get("unchanged", ("not run",))[0] == "accepted", detail=seen)
    checks.check("a template whose wheel lacks the worker module its console script names is refused",
                 refused("worker module missing", "wheel"), "real-worker", detail=seen)
    checks.check("a template whose plugin program names no console script module of its own is refused",
                 refused("no console script for the program", "wheel"), "real-worker", detail=seen)
    checks.check("the SDK's own test peer standing in for the template's worker is refused",
                 refused("the SDK's own peer as the worker", "yuki_plugin_sdk"), "real-worker", detail=seen)
    checks.check("an SDK wheel whose SHA-256 is not the release's is refused before anything installs it",
                 refused("SDK wheel tampered", "sha-256"), "sdk-hash", detail=seen)
    checks.check("a uv.lock pinning the SDK wheel at another hash than the release is refused",
                 refused("uv.lock pins another SDK hash", "uv.lock"), "sdk-hash", detail=seen)
    checks.check("an SDK wheel changed by its zip comment alone, with uv.lock relocked to it, is refused by the "
                 "release's digest on the formal path, before the worker's environment is made",
                 refused("the SDK wheel's zip comment changed, uv.lock relocked to it", "sha-256", "release") and
                 installs.get("rezipped") is False, "sdk-hash", detail={"outcomes": seen, "installs": installs})
    for name in ("a log line before the handshake", "a JSON log line before the handshake",
                 "a log line after the handshake"):
        checks.check(f"a worker writing {name} on stdout is refused", refused(name, "stdout", "frame"), "stdio-log",
                     detail=seen)
    checks.check("a console script that hands the process to Node is refused, by the program the worker's process "
                 "runs", refused("Node behind the console script", "node", "cpython"), "node-server", detail=seen)
    checks.check("a worker whose process is Node only after a restart is refused, by the program its new process runs",
                 refused("Node behind the console script once the worker restarts", "node", "cpython"), "node-server",
                 detail=seen)
    checks.check("a worker writing diagnostics on stderr, a plain line and a JSON log line, beside its agreement "
                 "receipt is accepted: stderr is for diagnostics, the receipt is read as its own line",
                 outcomes.get("diagnostics on stderr, a plain line and a JSON log line", ("not run",))[0] == "accepted",
                 "stdio-log", detail=seen)
    checks.check("a worker writing 512 KiB of diagnostics on stderr before its first frame is accepted, restarts in "
                 "both directions included: each side's stderr is read from the moment it starts",
                 outcomes.get("512 KiB of diagnostics on stderr before the first frame", ("not run",))[0] == "accepted",
                 "stdio-log", detail=seen)
    checks.check("a worker that leaves a helper of its own running in its process group is refused, and the helper "
                 "is ended with the group: the stage owns every process group it starts",
                 refused("a helper of the worker's own left running in its group", "group") and
                 installs.get("helpers left running") == [], "node-server",
                 detail={"outcomes": seen, "helpers left running": installs.get("helpers left running")})
    return seen


def dist_fixtures(checks, ctx, base):
    """A legacy fixture dist against a source changed after it was built, a dist changed after its stamp, one with no
    stamp, and packaging outputs that still hold dependencies."""
    def compute():
        lr, dist = ctx.lr, base / "legacy-dist"
        dist.mkdir(parents=True)
        for name in DIST_FILES:
            (dist / name).write_bytes(b"legacy fixture")
        stamp = {"sources": lr.static_sources(ctx.root / FRONTEND, ctx.lock), "files": lr.dist_files(dist)}
        (dist / lr.STAMP).write_text(json.dumps(stamp), encoding="utf-8")
        outcomes = {}
        source = base / "frontend"
        shutil.copytree(ctx.root / FRONTEND, source, ignore=shutil.ignore_patterns("node_modules", "dist", "._*"))
        outcomes["fresh"] = refusal(lr, lambda: lr.verify_dist(dist, source, ctx.lock))
        main = source / "src/main.ts"
        main.write_text(main.read_text(encoding="utf-8") + "\nexport const edited = true;\n", encoding="utf-8")
        outcomes["source changed after the build"] = refusal(lr, lambda: lr.verify_dist(dist, source, ctx.lock))
        changed = base / "dist-changed"
        shutil.copytree(dist, changed)
        (changed / "main.js").write_text("console.log('changed');\n", encoding="utf-8")
        outcomes["dist changed after its stamp"] = refusal(
            lr, lambda: lr.verify_dist(changed, ctx.root / FRONTEND, ctx.lock))
        bare = base / "dist-unstamped"
        shutil.copytree(dist, bare)
        (bare / lr.STAMP).unlink()
        outcomes["dist without its stamp"] = refusal(lr, lambda: lr.verify_dist(bare, ctx.root / FRONTEND, ctx.lock))
        left = {}
        for label, relative in {"node_modules": "node_modules/typescript/package.json", "a venv": ".venv/pyvenv.cfg",
                                "a package cache": ".npm/_cacache/index-v5/00"}.items():
            output = base / ("packaged-" + label.replace(" ", "-"))
            shutil.copytree(dist, output / "dist")
            (output / relative).parent.mkdir(parents=True, exist_ok=True)
            (output / relative).write_text("{}\n", encoding="utf-8")
            left[label] = lr.leftovers(output)
        left["the legacy fixture output"] = lr.leftovers(dist)
        sibling = base / "package-root"
        (sibling / "admin-web-frontend/node_modules/typescript").mkdir(parents=True)
        (sibling / "admin-web-frontend/node_modules/typescript/package.json").write_text("{}\n", encoding="utf-8")
        outcomes["node_modules beside the dist in the final package root"] = refusal(
            lr, lambda: keep(ctx, sibling, "admin-web-frontend", {"dist": dist}))
        left["the run's final package root"] = lr.leftovers(ctx.output / "packages")
        return outcomes, left
    found, error = attempt(compute)
    outcomes, left = found or ({}, {})
    seen = shown(outcomes) or error

    def state(name):
        return outcomes.get(name, ("not run", error))
    checks.check("the legacy fixture dist verifies against an unchanged copy of its source", state("fresh")[0] ==
                 "accepted", detail=seen)
    checks.check("a dist whose source changed after it was built is refused as stale, naming the changed file",
                 state("source changed after the build")[0] == "refused" and
                 "src/main.ts" in state("source changed after the build")[1], "stale-dist", detail=seen)
    checks.check("a dist changed after its stamp was written is refused",
                 state("dist changed after its stamp")[0] == "refused", "stale-dist", detail=seen)
    checks.check("a dist with no stamp is refused: its source cannot be shown",
                 state("dist without its stamp")[0] == "refused", "stale-dist", detail=seen)
    checks.check("a packaging output still holding node_modules, a venv or a package cache is found",
                 all(left.get(label) for label in ("node_modules", "a venv", "a package cache")), "leftover",
                 detail=left or error)
    checks.check("the legacy fixture dist holds none", "the legacy fixture output" in left and
                 left["the legacy fixture output"] == [], "leftover", detail=left or error)
    checks.check("packaging the dist into a final package root that holds node_modules beside it is refused, naming "
                 "it: the scan is of the whole package root", state(
                     "node_modules beside the dist in the final package root")[0] == "refused" and
                 "node_modules" in str(state("node_modules beside the dist in the final package root")[1]),
                 "leftover", detail=seen)
    checks.check("the run's final package root holds no installed dependency or package cache",
                 left.get("the run's final package root") == [], "leftover", detail=left or error)
    return {"verify": seen, "leftovers": left or error}


def escape_fixtures(checks, ctx, base):
    """Environments that send a cache, a venv or a temporary outside the controlled roots, a stage that leaves a
    venv or node_modules in its unit, and downloads into the places Electron and Playwright choose when their
    cache variables are not honoured.

    What the audit sees, and what it cannot: every stage's children get a HOME and XDG roots of the stage's own,
    under its place in the controlled TMPDIR, so the default cache places of the tools they run are the stage's,
    inside a root K16 measures; the audit reads that private HOME and the controlled caches. A child that ignores
    HOME and writes to an absolute path elsewhere on the host is not observed: no snapshot of these places can see
    it."""
    # npm reads its configuration in any case of the npm_config_ prefix, and NPM_CONFIG_CACHE beside a compliant
    # npm_config_cache is the same key with another value, which npm might take.
    variables = ("npm_config_cache", "UV_CACHE_DIR", "PLAYWRIGHT_BROWSERS_PATH", "ELECTRON_CACHE", "TMPDIR",
                 "UV_PROJECT_ENVIRONMENT", "npm_config_prefix", "NPM_CONFIG_CACHE", "NPM_CONFIG_PREFIX",
                 "npm_config_CACHE")

    def environments():
        # A host's roots made in one test folder, beside the place that stands for outside them: so the outside
        # is outside under any host's real roots, also hjw Linux's, whose checkout lies inside its controlled root.
        lr, budget = ctx.lr, ctx.budget
        top = base / "roots"
        outside = top / "outside"
        shapes = {
            "hjw Linux: one controlled root, no env root of its own, the checkout under runs/<id>": {
                "controlled_root": top / "linux", "env_root": top / "linux", "checkout": top / "linux/runs/run-id"},
            "the Mac: an env root apart from the controlled root, the checkout in neither": {
                "controlled_root": top / "mac/controlled", "env_root": top / "mac/env", "checkout": top / "checkout"}}
        found = {}
        for shape, spec in shapes.items():
            for folder in (*spec.values(), outside):
                folder.mkdir(parents=True, exist_ok=True)
            linux = spec["env_root"] == spec["controlled_root"]
            contained = {
                "outside is in neither root, and neither root in it":
                    not any(lr.within(outside, spec[k]) or lr.within(spec[k], outside)
                            for k in ("controlled_root", "env_root")),
                "both are in the fixture's own test folder": all(lr.within(p, top) for p in (outside, *spec.values())),
                "the checkout lies where that host keeps it": lr.within(spec["checkout"], spec["controlled_root"])
                if linux else not lr.within(spec["checkout"], spec["env_root"])}
            cfg = dict(ctx.cfg, controlled_root=spec["controlled_root"], env_root=spec["env_root"])
            inside = dict(ctx.env, **budget.controlled_env(ctx.policy, spec["controlled_root"], spec["env_root"]))

            def place(env):
                return lr.Place(budget, cfg, ctx.policy, ctx.lock, "escape", env, root=spec["checkout"]).reclaim()
            outcomes = {name: list(refusal(lr, lambda: place(dict(inside, **{name: str(outside / name)}))))
                        for name in variables}
            found[shape] = {"contained": contained, "refused": outcomes,
                            "nothing outside": list(refusal(lr, lambda: place(inside)))}
        return found
    shapes, error = attempt(environments)
    checks.check("the escape fixture's outside place is outside both roots, and inside its own test folder, under the "
                 "roots of hjw Linux and of the Mac alike", bool(shapes) and all(
                     all(s["contained"].values()) for s in shapes.values()), "escape", detail=shapes or error)
    checks.check("a stage whose npm, uv, Electron or Playwright cache, temporary folder, project venv or npm prefix "
                 "points outside the controlled roots is refused before it starts, naming the variable, under either "
                 "host's roots; the same environment with nothing outside is accepted", bool(shapes) and all(
                     all(state == "refused" and name.lower() in why.lower()
                         for name, (state, why) in s["refused"].items()) and
                     set(s["refused"]) == set(variables) and s["nothing outside"][0] == "accepted"
                     for s in shapes.values()), "escape", detail=shapes or error)

    def effective():
        # What the installed npm will use, asked in the folder it builds in, before npm ci: the logs folder an
        # environment variable moves outside the roots, in either spelling, is refused before npm installs anything.
        lr, budget = ctx.lr, ctx.budget
        top = base / "npm-roots"
        controlled, env_root, outside = top / "controlled", top / "env", top / "outside"
        for folder in (controlled, env_root, outside):
            folder.mkdir(parents=True)
        cfg = dict(ctx.cfg, controlled_root=controlled, env_root=env_root)
        inside = dict(ctx.env, **budget.controlled_env(ctx.policy, controlled, env_root))
        found = {}
        for label, change in {"the controlled environment as it is": {},
                              "npm_config_logs_dir outside the roots": {"npm_config_logs_dir": str(outside / "a")},
                              "NPM_CONFIG_LOGS_DIR outside the roots": {"NPM_CONFIG_LOGS_DIR": str(outside / "b")}
                              }.items():
            seen, place = [], None
            try:
                with mock.patch.object(lr, "subprocess", recorder(subprocess, seen)):
                    place = lr.Place(budget, cfg, ctx.policy, ctx.lock, "npm", dict(inside, **change), root=ctx.root)
                    outcome = list(refusal(lr, lambda: lr.static_dist(ctx.root / FRONTEND, place.work / "dist",
                                                                       place, ctx.lock)))
            except Stop as stop:
                outcome = ["stopped at its first build command", str(stop)]
            finally:
                if place is not None:
                    place.reclaim()
            found[label] = {"outcome": outcome[:1] if outcome[0] == "accepted" else outcome,
                            "commands": [" ".join(c["tool"][:2]) for c in seen],
                            "outside written": sorted(p.name for p in outside.rglob("*"))}
        return found
    npm, error = attempt(effective)
    npm = npm or {}
    as_is = npm.get("the controlled environment as it is", {})
    checks.check("npm's cache and logs folder, as the installed npm resolves them in the folder it builds in, are "
                 "checked before npm installs anything: a logs folder outside the controlled roots, set as "
                 "npm_config_logs_dir or as NPM_CONFIG_LOGS_DIR, is refused naming it, and npm writes nothing there",
                 bool(npm) and as_is.get("commands") == ["npm ci"] and all(
                     npm[k]["outcome"][0] == "refused" and "logs" in npm[k]["outcome"][1] and
                     npm[k]["commands"] == [] and npm[k]["outside written"] == []
                     for k in ("npm_config_logs_dir outside the roots", "NPM_CONFIG_LOGS_DIR outside the roots")),
                 "escape", detail=npm or error)

    def residue():
        # A unit in a repository of its own, so its residue is this fixture's alone.
        repo = base / "repo"
        unit = repo / "plugins/demo"
        unit.mkdir(parents=True)
        (unit / "package.json").write_text("{}\n", encoding="utf-8")
        (repo / ".gitignore").write_text("node_modules/\n.venv/\n", encoding="utf-8")
        git_commit(repo)
        found = {}
        for label, folder in {"a venv in the unit": ".venv", "node_modules in the unit": "node_modules"}.items():
            place = ctx.place("residue", root=repo, scope=("plugins/demo",))
            if folder == ".venv":
                place.run(["uv", "venv", "--python", sys.executable, str(unit / folder)], unit)
            else:
                (unit / folder / "x").mkdir(parents=True)
                (unit / folder / "x/index.js").write_text("\n", encoding="utf-8")
            found[label] = place.residue()
            place.reclaim()
            shutil.rmtree(unit / folder)
        return found
    left, error = attempt(residue)
    checks.check("a stage that leaves a venv or node_modules in a unit it builds is found",
                 bool(left) and all(left.values()), "escape", detail=left or error)

    def downloads():
        # The places stand in for the user's real home a home of the fixture's own, which the case writes in itself
        # as another program of the user's would: the case never writes in the real one.
        lr, user = ctx.lr, base / "user-home"
        user.mkdir(parents=True)
        env = dict(ctx.env, HOME=str(user), XDG_CACHE_HOME=str(user / ".cache"))
        found = {}
        place = ctx.place("download", env=env)
        seen = json.loads(place.run([sys.executable, "-I", "-c", SEEN], place.work)["stdout"])
        found["what a stage's child is given"] = {"seen": seen, "inside the place": {
            k: v is not None and (v == os.devnull or lr.within(v, place.work)) for k, v in seen.items()}}
        place.reclaim()
        for label in TOOLS_LANDING:
            place = ctx.place("download", env=env)
            landed = place.run([sys.executable, "-I", "-c", LANDING, label], place.work)["stdout"].strip()
            found[label] = {"landed": landed, "inside the place": lr.within(landed, place.work),
                            "escapes": place.escapes()}
            place.reclaim()
        place = ctx.place("download", env=env)
        place.run([sys.executable, "-I", "-c", "import time; time.sleep(0.1)"], place.work)
        (user / ".cache/uv/archive-v0/concurrent").mkdir(parents=True)
        (user / ".cache/uv/archive-v0/concurrent/payload").write_bytes(b"0" * 4096)
        found["another program writing in the user's home meanwhile"] = {"escapes": place.escapes()}
        place.reclaim()
        accounted = ctx.place("download", env=env)
        controlled = Path(accounted.env["PLAYWRIGHT_BROWSERS_PATH"]) / f"ext073-fixture-{os.getpid()}"
        try:
            accounted.run([sys.executable, "-I", "-c", f"import pathlib; p = pathlib.Path({str(controlled)!r}); "
                           "p.mkdir(); (p / 'payload').write_bytes(b'0' * 4096)"], accounted.work)
            name = "PLAYWRIGHT_BROWSERS_PATH"
            found["Playwright into the controlled cache"] = {
                "escapes": accounted.escapes(),
                "added_bytes": accounted.cache_bytes()[name] - accounted.cache_before[name]}
        finally:
            shutil.rmtree(controlled, ignore_errors=True)
            accounted.reclaim()
        return found
    got, error = attempt(downloads)
    got = got or {}
    given = got.get("what a stage's child is given", {}).get("inside the place", {})
    checks.check("a stage's children get a HOME, XDG roots and npm and pip configuration of the stage's own, under its "
                 "place in the controlled TMPDIR", bool(given) and set(given) == set(json.loads(SEEN_KEYS)) and
                 all(given.values()), "download", detail=got or error)
    checks.check("a Playwright, Electron, electron-builder or legacy electron-download download into the place the "
                 "tool itself computes from HOME is found, by the path it wrote, inside the stage's accounted place",
                 all(got.get(k, {}).get("inside the place") and any(got[k]["landed"] in e for e in got[k]["escapes"])
                     for k in TOOLS_LANDING), "download", detail=got or error)
    checks.check("another program writing in the user's own home while a stage runs is not the stage's escape",
                 got.get("another program writing in the user's home meanwhile", {}).get("escapes", ["not run"]) == [],
                 "escape", detail=got or error)
    accounted = got.get("Playwright into the controlled cache", {})
    checks.check("the same download into the controlled Playwright cache is no escape, and the cache grew by the bytes "
                 "it wrote", accounted.get("escapes", ["not run"]) == [] and
                 (accounted.get("added_bytes") or 0) >= 4096, "download", detail=got or error)
    return {"refused_environments": shapes, "npm": npm or error, "residue": left, "downloads": got or error}


def ps():
    return subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True, text=True).stdout.splitlines()


def kill_marked(marker):
    """Ends whatever a fixture left running, so a red run leaves nothing behind either."""
    for line in ps():
        pid, _, args = line.strip().partition(" ")
        if marker in args and pid.isdigit():
            try:
                os.kill(int(pid), 9)
            except ProcessLookupError:
                pass


def process_fixture(checks, ctx, base):
    """A stage interrupted while its command runs; a process group the stage started, its leader gone and a child of
    it still running; a group the stage started whose processes have all exited, its leader not yet reaped; a
    process the stage did not start whose command line names the stage's place; and a process listing that cannot be
    read. The stage ends and waits out exactly the groups it started, grandchildren included, before its place is
    removed; an exited process runs nothing; a command line naming the place is a diagnosis, never a reason to end a
    process; an unreadable listing is an error, never an empty one."""
    lr, found = ctx.lr, {}
    marker = f"ext073-process-{uuid.uuid4().hex[:8]}"
    sleeper = [sys.executable, "-c", "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', "
               "'import time; time.sleep(120)', sys.argv[1]]); time.sleep(120)", marker]

    class Interrupted(subprocess.Popen):
        def communicate(self, *args, **kwargs):
            if marker in " ".join(map(str, self.args)):
                time.sleep(0.5)  # the command and its child are both running
                raise KeyboardInterrupt
            return super().communicate(*args, **kwargs)

    def interrupted():
        place = ctx.place("interrupted")
        proxy = types.SimpleNamespace(**{k: getattr(subprocess, k) for k in dir(subprocess) if not k.startswith("__")})
        proxy.Popen = Interrupted
        raised = None
        try:
            with mock.patch.object(lr, "subprocess", proxy):
                place.run(sleeper, place.work)
        except KeyboardInterrupt:
            raised = "KeyboardInterrupt"
        left = [line for line in ps() if marker in line]
        kill_marked(marker)
        place.reclaim()
        return {"raised": raised, "left_running_once_run_returned": left}

    def owned():
        # The stage's own group: its leader has exited and been reaped, its child still runs in the group.
        place = ctx.place("owned")
        leader = subprocess.Popen([sys.executable, "-c", "import subprocess, sys; subprocess.Popen([sys.executable, "
                                   "'-c', 'import time; time.sleep(120)', sys.argv[1]])", marker + "-owned"],
                                  start_new_session=True)
        leader.wait()
        place.groups.append(leader.pid)
        outcome = refusal(lr, place.reclaim)
        return {"reclaim": list(outcome) if outcome[0] == "refused" else ["accepted"],
                "left_after_reclaim": [line for line in ps() if marker + "-owned" in line],
                "named_left_running": [str(item) for item in place.left_running],
                "group": leader.pid, "place_removed": not place.work.exists()}

    def exited():
        # The stage's own group, every process of it exited and its leader not yet reaped, as a side is between its
        # exit and its reaping. Linux still signals such a group, macOS refuses with EPERM; it runs nothing either way.
        import handshake_wire
        place = ctx.place("exited")
        leader = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)

        def state():
            return subprocess.run(["ps", "-o", "stat=", "-p", str(leader.pid)], capture_output=True,
                                  text=True).stdout.strip()
        try:
            deadline = time.monotonic() + 10
            while not state().startswith("Z") and time.monotonic() < deadline:
                time.sleep(0.02)
            seen = {"state": state(), "gone": lr.group_gone(leader.pid),
                    "alive": handshake_wire.group_alive(leader.pid)}
            place.groups.append(leader.pid)
            started = time.monotonic()
            outcome = refusal(lr, place.reclaim)
            return dict(seen, reclaim=list(outcome) if outcome[0] == "refused" else ["accepted"],
                        seconds=round(time.monotonic() - started, 2), place_removed=not place.work.exists(),
                        named_left_running=[str(item) for item in place.left_running])
        finally:
            leader.wait()

    def bystander():
        # Not the stage's: another program, as the operator's tail of a log, whose command line names the place.
        place = ctx.place("bystander")
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", str(place.work / "log"),
                                  marker + "-bystander"], start_new_session=True)
        try:
            outcome = refusal(lr, place.reclaim)
            other.poll()
            return {"reclaim": list(outcome) if outcome[0] == "refused" else ["accepted"],
                    "running_after_reclaim": other.returncode is None, "place_removed": not place.work.exists(),
                    "diagnosis": place.describe().get("processes_naming_the_place"), "pid": other.pid}
        finally:
            other.kill()
            other.wait()

    def unreadable():
        place = ctx.place("unreadable")
        proxy = types.SimpleNamespace(**{k: getattr(subprocess, k) for k in dir(subprocess) if not k.startswith("__")})
        proxy.run = lambda *a, **k: subprocess.CompletedProcess(a[0], 1, "", "ps: cannot read the process table")
        with mock.patch.object(lr, "subprocess", proxy):
            outcome = refusal(lr, lambda: lr.processes_under(place.work))
        place.reclaim()
        return list(outcome) if outcome[0] == "refused" else ["accepted", outcome[1]]
    import handshake_wire

    def unlisted_ps():
        """subprocess as a module sees it, where ps cannot be started, as in Astra's read-only run."""
        proxy = types.SimpleNamespace(**{k: getattr(subprocess, k) for k in dir(subprocess) if not k.startswith("__")})

        def run(argv, *args, **kwargs):
            if Path(str(argv[0])).name == "ps":
                raise PermissionError(1, "Operation not permitted", "ps")
            return subprocess.run(argv, *args, **kwargs)
        proxy.run = run
        return proxy

    def group(tag):
        """A process group of the stage's own, a sleeper and its child; its leader is reaped when it ends."""
        leader = subprocess.Popen([*sleeper[:-1], f"{marker}-{tag}"], start_new_session=True)
        threading.Thread(target=leader.wait, daemon=True).start()
        return leader.pid

    def zombie():
        """A process group of the stage's own whose one process has exited and is not reaped."""
        leader = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        deadline = time.monotonic() + 10
        while not subprocess.run(["ps", "-o", "stat=", "-p", str(leader.pid)], capture_output=True,
                                 text=True).stdout.strip().startswith("Z") and time.monotonic() < deadline:
            time.sleep(0.02)
        return leader

    def unlisted():
        # Astra r3 B9: two groups the stage started, and no process table to read.
        place = ctx.place("unlisted")
        groups = [group("unlisted-a"), group("unlisted-b")]
        place.groups.extend(groups)
        time.sleep(0.3)
        proxy = unlisted_ps()
        with mock.patch.object(lr, "subprocess", proxy), mock.patch.object(handshake_wire, "subprocess", proxy):
            outcome = refusal(lr, place.reclaim)
        return {"reclaim": list(outcome) if outcome[0] == "refused" else ["accepted"], "groups": groups,
                "still_registered": list(place.groups), "named_left_running": list(place.left_running),
                "left_after_reclaim": [line for line in ps() if f"{marker}-unlisted-" in line],
                "place_removed": not place.work.exists()}

    def unconfirmed():
        # One group whose end the missing table cannot confirm, as one holding only a process not yet reaped, ahead
        # of one that can still be ended: the second is ended all the same, and the first is named.
        place = ctx.place("unconfirmed")
        dead, live = zombie(), group("unconfirmed")
        place.groups.extend([dead.pid, live])
        proxy = unlisted_ps()
        try:
            with mock.patch.object(lr, "subprocess", proxy), mock.patch.object(handshake_wire, "subprocess", proxy):
                outcome = refusal(lr, place.end_groups)
            return {"end_groups": [outcome[0], str(outcome[1])[:600]], "unconfirmed": dead.pid, "ended": live,
                    "still_registered": list(place.groups),
                    "left_after": [line for line in ps() if f"{marker}-unconfirmed" in line]}
        finally:
            dead.wait()
            place.groups[:] = []
            place.reclaim()

    def wire():
        # The wire's own cleanup, two sides and no process table to read.
        async def both():
            started = []
            sides = [await handshake_wire.start([*sleeper[:-1], f"{marker}-wire-{n}"], base, ctx.env, started)
                     for n in "ab"]
            await asyncio.sleep(0.3)
            proxy = unlisted_ps()
            with mock.patch.object(handshake_wire, "subprocess", proxy):
                try:
                    await handshake_wire.end_all([p for p, _ in sides], [s for _, s in sides], started)
                    raised = None
                except Exception as error:  # what the wire's cleanup raised
                    raised = f"{type(error).__name__}: {error}"
            return {"raised": raised, "still_started": list(started),
                    "sides_exited": [p.returncode is not None for p, _ in sides]}
        base.mkdir(parents=True, exist_ok=True)
        try:
            return asyncio.run(both())
        finally:
            found_left = [line for line in ps() if f"{marker}-wire-" in line]
            kill_marked(f"{marker}-wire-")
            if found_left:
                raise RuntimeError(f"the wire left running: {found_left}")
    def timed_out():
        # Astra r3 B10: a command whose leader exits 0 at once while its child holds stdout past the timeout.
        place = ctx.place("timed-out")
        command = [sys.executable, "-c", "import subprocess, sys; subprocess.Popen([sys.executable, '-c', "
                   "'import time; time.sleep(60)', sys.argv[1]])", f"{marker}-timed"]
        seen = {}
        try:
            for check in (True, False):
                outcome = refusal(lr, lambda: place.run(command, place.work, timeout=1, check=check))
                seen[f"check={check}"] = {
                    "outcome": [outcome[0], str(outcome[1])[-300:]] if outcome[0] == "refused" else
                    ["accepted", outcome[1]["exit_code"]],
                    "record": {k: place.commands[-1].get(k, "not recorded") for k in
                               ("exit_code", "group_empty", "timed_out")}}
        finally:
            place.reclaim()
        seen["left"] = [line for line in ps() if f"{marker}-timed" in line]
        return seen
    for name, action in (("interrupted", interrupted), ("owned", owned), ("exited", exited),
                         ("bystander", bystander), ("unreadable", unreadable), ("unlisted", unlisted),
                         ("unconfirmed", unconfirmed), ("wire", wire), ("timed out", timed_out)):
        found[name], error = attempt(action)
        found[name] = found[name] or error
    kill_marked(marker)
    got = found["interrupted"]
    checks.check("a stage interrupted while its command runs ends the command's whole process group and waits for it "
                 "before the interruption goes on", isinstance(got, dict) and got["raised"] == "KeyboardInterrupt" and
                 got["left_running_once_run_returned"] == [], "node-server", detail=found)
    got = found["owned"]
    checks.check("a process group the stage started is ended by its reclaim, with the child still running in it once "
                 "its leader is gone, and seen gone before the place is removed; the stage names the group it left "
                 "running", isinstance(got, dict) and got["reclaim"] == ["accepted"] and got["place_removed"] and
                 got["left_after_reclaim"] == [] and any(str(got["group"]) in item for item in
                                                        got["named_left_running"]), "node-server", detail=found)
    got = found["exited"]
    checks.check("a process group the stage started whose processes have all exited, its leader not yet reaped, runs "
                 "nothing: it is seen gone, on Linux and macOS alike, and the stage's reclaim removes its place at "
                 "once without naming it left running", isinstance(got, dict) and got["state"].startswith("Z") and
                 got["gone"] is True and got["alive"] is False and got["reclaim"] == ["accepted"] and
                 got["place_removed"] and got["named_left_running"] == [] and got["seconds"] < 5, "node-server",
                 detail=found)
    got = found["bystander"]
    checks.check("a process the stage did not start is never ended by its reclaim, though its command line names the "
                 "stage's place: it is named for diagnosis, and the place is still removed",
                 isinstance(got, dict) and got["running_after_reclaim"] and got["place_removed"] and
                 any(str(got["pid"]) in line for line in got["diagnosis"] or []), "node-server", detail=found)
    checks.check("a process listing that cannot be read is an error, never an empty listing",
                 isinstance(found["unreadable"], list) and found["unreadable"][0] == "refused", "node-server",
                 detail=found)
    got = found["unlisted"]
    checks.check("a stage whose process table cannot be read still ends and waits out every process group it started: "
                 "each is signalled and seen gone, its place removed, and each is named left running with why its "
                 "processes could not be listed", isinstance(got, dict) and got["reclaim"] == ["accepted"] and
                 got["still_registered"] == [] and got["left_after_reclaim"] == [] and got["place_removed"] and
                 all(any(str(g) in item and "cannot be listed" in item for item in got["named_left_running"])
                     for g in got["groups"]), "node-server", detail=found)
    got = found["unconfirmed"]
    checks.check("a process group whose end cannot be confirmed, the table unreadable, does not stop the stage's "
                 "cleanup: the next group is ended all the same, and the stage is refused at the end naming the one "
                 "it could not confirm, which stays registered", isinstance(got, dict) and
                 got["end_groups"][0] == "refused" and str(got["unconfirmed"]) in got["end_groups"][1] and
                 got["still_registered"] == [got["unconfirmed"]] and got["left_after"] == [], "node-server",
                 detail=found)
    got = found["wire"]
    checks.check("the wire's cleanup, ps unable to start, still ends every side's process group and waits each out, "
                 "and gives each up from its owner's list once it is seen gone", isinstance(got, dict) and
                 got["raised"] is None and got["still_started"] == [] and got["sides_exited"] == [True, True],
                 "node-server", detail=found)
    got = found["timed out"]
    checks.check("a command that runs past its timeout fails, its group ended first, whatever its leader's exit code "
                 "and whether or not its caller checks that code: its record says it timed out",
                 isinstance(got, dict) and got["left"] == [] and all(
                     got[k]["outcome"][0] == "refused" and got[k]["record"]["timed_out"] is True and
                     got[k]["record"]["exit_code"] == 0 for k in ("check=True", "check=False")), "node-server",
                 detail=found)
    return found


def git_commit(repo):
    for argv in (["init", "-q"], ["add", "-A"],
                 ["-c", "user.name=fixture", "-c", "user.email=fixture@invalid", "commit", "-qm", "fixture"]):
        subprocess.run(["git", "-C", str(repo), *argv], check=True, capture_output=True)


def soft_fixture(checks, ctx, base):
    """A real stage whose python_build is over a reference of one byte while the host total stays within H, and the
    same stage against an H below the host total."""
    def compute():
        lr, found = ctx.lr, {}
        for label, change in {"soft reference of one byte": {"python_build": 1},
                              "H below the host total": {"hard_limit_bytes": 1, "warning_bytes": 1}}.items():
            policy = json.loads(json.dumps(ctx.policy))
            if "python_build" in change:
                policy["categories"]["python_build"]["soft_guidance_bytes"] = change["python_build"]
            else:
                policy.update(change)

            def work(place):
                (place.work / "wheel.bin").write_bytes(b"0" * 65536)
                time.sleep(0.2)
            record, _ = lr.run_stage(ctx.budget, policy, ctx.place("soft"), work, fresh_meter(ctx),
                                     category="python_build", interval=0.1)
            found[label] = {"status": record["status"], "verdict": record["verdict"],
                            "peak_observed": record["peak_observed"]}
        return found
    outcomes, error = attempt(compute)
    outcomes = outcomes or {}
    soft = outcomes.get("soft reference of one byte")
    checks.check("a stage over its soft python_build reference with the host total within H passes, with a warning",
                 bool(soft) and soft["status"] == "pass" and soft["verdict"]["status"] == "pass" and
                 soft["verdict"]["soft"]["python_build"]["over"] and bool(soft["verdict"]["warnings"]),
                 "soft-guidance", detail=outcomes or error)
    hard = outcomes.get("H below the host total")
    checks.check("the same stage fails once an observation is over H", bool(hard) and hard["verdict"]["status"] ==
                 "fail", "soft-guidance", detail=outcomes or error)
    return outcomes or error


DESKTOP_OUTPUT = {"node_modules/electron/dist/Electron": 3 << 20, "out/renderer/index.js": 1 << 20,
                  "dist/mac-arm64/Yuki.app/Contents/Info.plist": 1 << 20}


# The host's total a slot holder outside a container answers with, in the container fixture.
HELD_TOTAL = 1234567
# A run in a container, as in the Mac's Docker Linux, where the registered repositories are not mounted: once with
# its environment naming the holder that answers for the host, once without. A child process of its own, so the
# case's stages keep their environment.
CONTAINER_METER = r"""
import json, os, sys
from pathlib import Path
root, roots, workspace, own = sys.argv[1], json.loads(sys.argv[2]), sys.argv[3], sys.argv[4]
sys.path[:0] = [root + "/ci/v4", root + "/ci"]
from case_kit import core
budget = core().budget
import language_runner as lr
cfg = budget.host(roots, "fixture", workspace)
found = {}
for name in ("answered by the holder", "no holder"):
    if name == "no holder":
        os.environ.pop(budget.OBSERVER)
    try:
        meter = lr.Meter(budget, cfg, None, lr.load_lock(), own=[Path(own)])
        found[name] = {"total": meter(), "coverage": meter.coverage}
    except lr.Refused as error:
        found[name] = {"refused": str(error)}
print(json.dumps(found))
"""


def in_container(ctx, roots, workspace, own, observer):
    """What a Meter in a container finds, where no registered repository of roots is there, while the slot holder
    outside answers HELD_TOTAL for the host in observer; and what it finds with no holder to ask."""
    budget, stop = ctx.budget, threading.Event()
    observer.mkdir()
    holder = threading.Thread(target=budget.answer_observations, args=(observer, lambda: HELD_TOTAL, stop),
                              daemon=True)
    holder.start()
    env = {k: v for k, v in ctx.env.items() if k != "YUKI_V4_LEASE"}
    env.update({budget.OBSERVER: str(observer), "YUKI_V4_HOST": "fixture"})
    try:
        done = subprocess.run([sys.executable, "-c", CONTAINER_METER, str(ctx.root), json.dumps(roots), str(workspace),
                               str(own)], env=env, capture_output=True, text=True, timeout=300)
    finally:
        stop.set()
        holder.join()
    return json.loads(done.stdout) if done.returncode == 0 and done.stdout.strip() else {"failed": done.stderr[-800:]}


def plant(top, files):
    for relative, size in files.items():
        (top / relative).parent.mkdir(parents=True, exist_ok=True)
        (top / relative).write_bytes(b"0" * size)
    return sum(files.values())


def desktop_fixture(checks, ctx, base):
    """Hosts of the three repositories in a workspace of the fixture's own. Which root of a host's total covers each
    repository's checkout is found from git in the workspace, never from the configuration the total is made from:
    build output in a registered Yuki-Desktop counts; a configuration that leaves out the Desktop checkout the
    workspace holds is refused, and so is one that registers no repository, as hjw's does, while the checkouts lie
    outside every measured root; where each run's snapshot lies under the controlled root, as on hjw, Desktop output
    there counts; a registered checkout git cannot read is never zero; and a folder the run writes outside every
    measured root, as the Mac's output folder, is counted in each observation."""
    def compute():
        lr, budget = ctx.lr, ctx.budget
        workspace = base / "workspace"
        names = {"core": "yuki-core", "extensions": "yuki-extensions", "desktop": "Yuki-Desktop"}
        for name in names.values():
            repo = workspace / name
            repo.mkdir(parents=True)
            (repo / ".gitignore").write_text("node_modules/\nout/\ndist/\n", encoding="utf-8")
            (repo / "README.md").write_text(name + "\n", encoding="utf-8")
            git_commit(repo)
        for top in ("controlled", "env"):
            (workspace / top).mkdir()

        def layout(repos, at="{workspace}/"):
            return {"hosts": {"fixture": {
                "platforms": {budget.platform_name(): {"controlled_root": "{workspace}/controlled",
                                                       "env_root": "{workspace}/env"}},
                "repos": {key: at + names[key] for key in repos}, "protected": [], "toolchains": [],
                "archive": "{workspace}/archive", "lock": "{workspace}/controlled/lock", "scan": [], "reasons": {}}}}

        def host(repos):
            return budget.host(layout(repos), "fixture", workspace)

        def total(cfg, found=workspace, **kw):
            return lr.Meter(budget, cfg, found, ctx.lock, **kw)()
        registered, found = host(names), {}
        found["before"] = total(registered)
        planted = plant(workspace / names["desktop"], DESKTOP_OUTPUT)
        found["after"] = total(registered)
        found["desktop left out"] = list(refusal(lr, lambda: total(host(("core", "extensions")))))
        found["no repository registered"] = list(refusal(lr, lambda: total(host(()))))
        run = workspace / "controlled/runs/desk-run"
        run.mkdir(parents=True)
        found["snapshot before"] = total(host(()), None, own=[run])
        plant(run, DESKTOP_OUTPUT)
        found["snapshot after"] = total(host(()), None, own=[run])
        output = base / "output"
        plant(output, {"packages/connector.whl": 1 << 20})
        found["output apart"] = total(registered)
        found["output counted"] = total(registered, accounted=[output])
        shutil.rmtree(workspace / names["desktop"] / ".git")
        found["desktop checkout unreadable"] = list(refusal(lr, lambda: total(registered)))
        found["in a container"] = in_container(ctx, layout(names, "{workspace}/outside the container/"), workspace,
                                               run, base / "observer")
        return dict(found, planted=planted)
    outcome, error = attempt(compute)
    outcome = outcome or {}

    def refused(name, *words):
        state, why = outcome.get(name, ("not run", error))
        return state == "refused" and all(word in str(why) for word in words)
    checks.check("build output in a registered Desktop checkout counts in the host's three-repository total",
                 bool(outcome) and outcome["after"] - outcome["before"] >= outcome["planted"], "desktop-total",
                 detail=outcome or error)
    checks.check("a host configuration that leaves out the Desktop checkout its workspace holds is refused, naming it",
                 refused("desktop left out", "Yuki-Desktop"), "desktop-total", detail=outcome or error)
    checks.check("a host that registers no repository, as hjw's, while the Desktop checkout lies outside every root it "
                 "measures is refused, naming it", refused("no repository registered", "Yuki-Desktop"),
                 "desktop-total", detail=outcome or error)
    checks.check("where each run's snapshot lies under the controlled root, as on hjw, Desktop output there counts",
                 bool(outcome) and outcome["snapshot after"] - outcome["snapshot before"] >= outcome["planted"],
                 "desktop-total", detail=outcome or error)
    checks.check("a registered Desktop checkout git cannot read is refused, never counted as zero",
                 refused("desktop checkout unreadable"), "desktop-total", detail=outcome or error)
    inside = outcome.get("in a container") or {}
    held, alone = inside.get("answered by the holder") or {}, inside.get("no holder") or {}
    checks.check("in a container whose slot holder answers for the host, as in the Mac's Docker Linux, the registered "
                 "checkouts it cannot see are the holder's to walk: the total is the holder's and the run's own folder "
                 "lies in a measured root; with no holder to ask, they are refused", held.get("total") == HELD_TOTAL
                 and bool(held.get("coverage")) and all(held["coverage"].values()) and
                 "git cannot read the registered repository" in str(alone.get("refused")), "desktop-total",
                 detail=inside or error)
    checks.check("a folder the run writes outside every root the host measures is counted in each observation",
                 bool(outcome) and outcome["output counted"] - outcome["output apart"] >= 1 << 20, "desktop-total",
                 detail=outcome or error)
    return outcome or error


def fresh_meter(ctx):
    """The run's meter with no rows and no categories, for a stage of a fixture's that runs inside another stage."""
    meter = copy.copy(ctx.meter)
    meter.rows, meter.categories = [], {}
    return meter


class Scripted:
    """A host whose total is value at every observation but the one the stage's own work asks for once armed, which
    is mark: the sampler's observations come from another thread."""

    def __init__(self, cfg, value, mark):
        self.cfg, self.rows, self.value, self.mark, self.armed = cfg, [], value, mark, False
        self.owner = threading.get_ident()

    def watch(self, categories):
        pass

    def __call__(self, mark=None):
        value = self.value
        if self.armed and threading.get_ident() == self.owner:
            value, self.armed = self.mark, False
        self.rows.append({"host": value, "categories": {}, **({"mark": mark} if mark else {})})
        return value


class Raced(Scripted):
    """As Scripted, with the sampler's observation landing between the stage's own one and whatever the stage does
    next: once the stage's own observation returns, its row is no longer the last."""

    def __call__(self, mark=None):
        own = self.armed and threading.get_ident() == self.owner
        value = super().__call__(mark)
        if own:
            sampler = threading.Thread(target=super().__call__)
            sampler.start()
            sampler.join()
        return value


def verdict_fixture(checks, ctx, base):
    """One verdict from every observation of the host: a stage whose own extra observation is over H fails though
    its timed ones are within it, and a receipt is measured only when the two formal stages all passed whole."""
    def compute():
        lr, h = ctx.lr, ctx.policy["hard_limit_bytes"]
        meter = Scripted(ctx.cfg, h // 2, h + 1)

        def work(place):
            meter.armed = True
            place.observe("the stage's largest moment")
            time.sleep(0.3)  # the sampler observes during the stage, so its record is evidence and only H decides
        record, _ = lr.run_stage(ctx.budget, ctx.policy, ctx.place("verdict"), work, meter, category="python_build",
                                 interval=0.05)
        raced = Raced(ctx.cfg, h // 2, h + 1)

        def raced_work(place):
            raced.armed = True
            place.observe("the stage's largest moment")
        race, _ = lr.run_stage(ctx.budget, ctx.policy, ctx.place("verdict-raced"), raced_work, raced,
                               category="python_build", interval=0.05)
        # Astra's record: the stage's row over H unmarked, the sampler's row after it marked.
        direct = lr.judge({"status": "pass", "problems": [], "observations": [{"at": "during", "bytes": h // 2}],
                           "peak_observed": h // 2,
                           "categories": [{"host": h + 1, "categories": {}},
                                          {"host": 123, "mark": "node_modules installed", "categories": {}}],
                           "marks": [{"mark": "node_modules installed", "host": 123}]}, ctx.policy, "python_build")
        real = {name: ctx.stages[name] for name in ("python", "python-connector")}
        failed = json.loads(json.dumps(real["python"]))
        failed["verdict"]["status"] = "fail"
        receipts = {}
        for label, stages in {"the connector stage alone": {"python-connector": real["python-connector"]},
                              "one backend stage failed": dict(real, python=failed),
                              "both backend stages": real}.items():
            view = types.SimpleNamespace(stages=stages, whole=dict(getattr(ctx, "whole", {})), cfg=ctx.cfg,
                                         context=ctx.context)
            receipts[label] = own_receipt(view)["status"]
        def peaks(stage):
            """The sampler's largest observation, as budget.stage recorded it, and the peaks the record publishes."""
            return {"timed": max(o["bytes"] for o in stage["observations"]), "published": stage["peak_observed"],
                    "sampler": stage.get("sampler_peak_observed")}
        return {**peaks(record), "verdict": record["verdict"], "receipts": receipts,
                "raced": {**peaks(race), "rows": [(row["host"], row.get("mark")) for row in race["categories"]],
                          "verdict": race["verdict"]["status"]},
                "direct": direct["status"]}
    outcome, error = attempt(compute)
    outcome = outcome or {}
    h = ctx.policy["hard_limit_bytes"]
    checks.check("a stage whose own extra observation is over H fails by its one verdict, though every timed "
                 "observation is within H", bool(outcome) and outcome["timed"] <= h and
                 outcome["verdict"]["status"] == "fail" and
                 outcome["verdict"]["problems"] == [f"an observation of the host is over H: {h + 1} > {h}"],
                 "soft-guidance", detail=outcome or error)
    raced = outcome.get("raced", {})
    checks.check("a stage's own observation over H fails it even when the sampler observes between that observation "
                 "and its mark: the mark is written with the observation, and the verdict comes from every row the "
                 "stage observed, marked or not", bool(raced) and raced["timed"] <= h and
                 (h + 1, "the stage's largest moment") in raced["rows"] and
                 raced["verdict"] == "fail" and outcome["direct"] == "fail", "soft-guidance",
                 detail=outcome or error)
    checks.check("a stage publishes as its peak_observed the largest of every row it recorded, its own marked "
                 "observation over H included, the value its verdict judges against H; the sampler's own peak stays "
                 "beside it as sampler_peak_observed", bool(raced) and all(
                     seen["published"] == h + 1 and seen["sampler"] == seen["timed"] <= h
                     for seen in (outcome, raced)), "soft-guidance", detail=outcome or error)
    checks.check("this run's receipt is measured only when the Python and connector stages both passed "
                 "whole", outcome.get("receipts") == {"the connector stage alone": "failed",
                                                      "one backend stage failed": "failed",
                                                      "both backend stages": "measured"},
                 "soft-guidance", detail=outcome or error)
    return outcome or error


def fixture_repo(repo):
    """A repository of one test-only Python unit, alpha, with no lock yet."""
    unit = repo / "plugins/alpha"
    (unit / "src/fixture_alpha").mkdir(parents=True)
    (unit / "src/fixture_alpha/__init__.py").write_text("VALUE = 'independent'\n", encoding="utf-8")
    (unit / "LICENSE").write_text("SPDX-License-Identifier: MIT\nTest-only original fixture.\n", encoding="utf-8")
    (unit / "pyproject.toml").write_text(
        '[project]\nname = "fixture-alpha"\nversion = "0.0.1"\nrequires-python = ">=3.12"\n'
        '[build-system]\nrequires = ["hatchling==1.27.0"]\nbuild-backend = "hatchling.build"\n', encoding="utf-8")
    (repo / "catalog").mkdir()
    (repo / "catalog/alpha.json").write_text(json.dumps({
        "unit_id": "alpha", "kind": "plugin", "path": "plugins/alpha", "ecosystem": "python", "version": "0.0.1",
        "tag_prefix": "alpha/v", "license": "MIT", "notices": ["LICENSE"],
        "source": {"kind": "test-only-original"}}), encoding="utf-8")
    return repo


def package_fixture(checks, ctx, base):
    """ci/package.py builds a Python unit through the language runner, so a .python-version above it, as one in the
    home folder above the controlled TMPDIR, cannot choose its interpreter: the cause of EXT-001's failure at
    uv build under devrun. The plain uv build of the same unit still fails there, so the fixture holds the cause."""
    def compute():
        import package
        repo = fixture_repo(base / "pinned" / "repo")
        unit = repo / "plugins/alpha"
        (base / "pinned" / ".python-version").write_text("3.7.17\n", encoding="utf-8")
        env = {k: v for k, v in ctx.env.items() if k not in ("VIRTUAL_ENV", "PYTHONPATH", "UV_PYTHON")}
        env["UV_PYTHON_DOWNLOADS"] = "never"
        uv = ctx.toolchains["uv"]["real"]  # the file the run verified, as the place runs it
        subprocess.run([uv, "lock", "--offline", "--python", sys.executable], cwd=unit, env=env, check=True,
                       capture_output=True)
        plain = subprocess.run([uv, "build", "--no-sources", "--out-dir", str(base / "pinned/plain")], cwd=unit,
                               env=env, capture_output=True, text=True)
        state, built = refusal(ctx.lr, lambda: package.build(repo, "alpha", base / "pinned/built"))
        return {"plain_uv_build": {"exit_code": plain.returncode, "stderr": plain.stderr[-600:]},
                "package_build": [state, built if state == "refused" else sorted(built["artifacts"])],
                "commands": [] if state == "refused" else [c["command"] for c in built["commands"]]}
    outcome, error = attempt(compute)
    checks.check("the fixture holds EXT-001's cause: a plain uv build under a .python-version asking for 3.7.17 finds "
                 "no interpreter", bool(outcome) and outcome["plain_uv_build"]["exit_code"] != 0 and
                 "3.7.17" in outcome["plain_uv_build"]["stderr"], detail=outcome or error)
    checks.check("ci/package.py builds the same unit there, through the language runner's locked build environment",
                 bool(outcome) and outcome["package_build"][0] == "accepted" and
                 any(name.endswith(".whl") for name in outcome["package_build"][1]) and
                 any("--no-build-isolation" in command for command in outcome["commands"]), detail=outcome or error)
    return outcome or error


def packaging_fixture(checks, ctx, base):
    """ci/package.py's own writing: the unit and the output folder lie under runs/<the run's own lease token>, as a
    checkout and its output do on hjw, so the commands of a Python build name the token in their argv and their
    working folder. What ci/package.py writes, the success manifest or the build failure, names the run's public ID
    instead. The wheel build is a stand-in that runs one command as one of the build's children and writes a wheel
    and an sdist, so nothing builds."""
    import package
    lr = ctx.lr
    token = ctx.env["YUKI_V4_LEASE"]
    public_id = "lease-" + sha(token.encode())[:12]

    def wheel(fails=False, leaves=None):
        def build(unit, out, place, lock, build_python=None):
            code = "import sys; sys.exit(3)" if fails else "pass"
            place.run([sys.executable, "-I", "-c", code, str(out)], unit)
            names = ["fixture_alpha-0.0.1-py3-none-any.whl", "fixture_alpha-0.0.1.tar.gz", *filter(None, [leaves])]
            for name in names:
                (Path(out) / name).parent.mkdir(parents=True, exist_ok=True)
                (Path(out) / name).write_bytes(b"stand-in")
            return {"wheel": Path(out) / "fixture_alpha-0.0.1-py3-none-any.whl",
                    "sdist": Path(out) / "fixture_alpha-0.0.1.tar.gz"}
        return build

    def build(label, stand_in, keeps=False):
        top = base / "runs" / token / label
        repo = fixture_repo(top / "repo")
        (repo / "plugins/alpha/uv.lock").write_text("version = 1\n", encoding="utf-8")
        out = top / "out"
        places, formal = [], lr.formal_place

        def held(*args, **kwargs):
            places.append(formal(*args, **kwargs))
            return places[-1]
        with mock.patch.object(lr, "python_wheel", stand_in), mock.patch.object(lr, "formal_place", held), \
                mock.patch.object(lr.shutil, "rmtree", (lambda *a, **k: None) if keeps else lr.shutil.rmtree):
            state, why = refusal(lr, lambda: package.build(repo, "alpha", out))
        for place in places:  # what the build could not remove, removed here
            shutil.rmtree(place.work, ignore_errors=True)
        written = {name: (out / name).read_text(encoding="utf-8") for name in
                   ("package-manifest.json", "build-failure.json") if (out / name).is_file()}
        # What the build's place keeps of its commands, as a case's evidence takes it.
        kept = json.dumps([place.describe() for place in places])
        return {"outcome": state if state == "accepted" else [state, str(why)[:600]],
                "written": {name: {"token": token in text, "public_id": public_id in text}
                            for name, text in written.items()},
                "place_records": {"token": token in kept, "public_id": public_id in kept}}
    found = {}
    for label, stand_in, keeps in (("built", wheel(), False), ("failed", wheel(fails=True), False),
                                   ("node_modules beside the wheel", wheel(leaves="node_modules/extra.js"), False),
                                   ("a place that cannot be removed", wheel(), True)):
        found[label], error = attempt(lambda: build(label.replace(" ", "-"), stand_in, keeps))
        found[label] = found[label] or error
    built, failed = found["built"], found["failed"]

    def recorded():
        # A Rust build's transcript, which ci/package.py takes from its commands as they ran, through record().
        path = base / "record.json"
        package.record(path, [{"command": ["cargo", "build"], "cwd": str(base / "runs" / token / "unit"),
                               "stderr": f"Compiling in runs/{token}"}])
        text = path.read_text(encoding="utf-8")
        return {"token": token in text, "public_id": public_id in text}
    found["a raw transcript through record()"], error = attempt(recorded)
    checks.check("ci/package.py's success manifest and its build failure, for a unit and an output folder under "
                 "runs/<lease token> as on hjw, name the run's public ID where their commands name the token, in an "
                 "argument and in the working folder, and never the token; so do the build place's own records, and "
                 "a raw transcript, as a Rust build's, written through record()",
                 isinstance(built, dict) and built["outcome"] == "accepted" and
                 built["written"].get("package-manifest.json") == {"token": False, "public_id": True} and
                 isinstance(failed, dict) and failed["outcome"][0] == "refused" and
                 failed["written"].get("build-failure.json") == {"token": False, "public_id": True} and
                 built["place_records"] == failed["place_records"] == {"token": False, "public_id": True} and
                 found["a raw transcript through record()"] == {"token": False, "public_id": True},
                 "escape", detail=dict(found, error=error))
    left = found["node_modules beside the wheel"]
    checks.check("ci/package.py scans its whole final package root, as the case's packaging does, before it writes a "
                 "manifest: node_modules beside the wheel and the sdist is refused, naming it, and no manifest is "
                 "written", isinstance(left, dict) and left["outcome"][0] == "refused" and
                 "node_modules" in left["outcome"][1] and "package-manifest.json" not in left["written"], "leftover",
                 detail=found)
    kept = found["a place that cannot be removed"]
    checks.check("ci/package.py writes no success manifest for a build whose place cannot be removed: the removal "
                 "is confirmed first, and its failure is the build's error",
                 isinstance(kept, dict) and kept["outcome"][0] == "refused" and "removed" in kept["outcome"][1] and
                 "package-manifest.json" not in kept["written"], "leftover", detail=found)

    def unslotted(label, lease):
        # ci/package.py run by hand: no lease, or a token shaped as one that holds no slot. Every build command is
        # recorded and stopped; the refusal must come first.
        repo = fixture_repo(base / label / "repo")
        (repo / "plugins/alpha/uv.lock").write_text("version = 1\n", encoding="utf-8")
        env = {k: v for k, v in ctx.env.items() if k != "YUKI_V4_LEASE"}
        env.update({"YUKI_V4_LEASE": lease} if lease else {})
        seen = []
        proxy = recorder(subprocess, seen)
        with mock.patch.object(package, "subprocess", proxy), mock.patch.object(lr, "subprocess", proxy), \
                mock.patch.dict(os.environ, env, clear=True):
            try:
                state, why = refusal(lr, lambda: package.build(repo, "alpha", base / label / "out"))
                outcome = [state, str(why)[:600] if state == "refused" else "built"]
            except Stop as stop:
                outcome = ["stopped at its first build command", str(stop)]
        return {"outcome": outcome, "commands": [c["command"] for c in seen]}
    for label, lease in (("no lease", None), ("a token that holds no slot", uuid.uuid4().hex)):
        found[label], error = attempt(lambda: unslotted(label.replace(" ", "-"), lease))
        found[label] = found[label] or error
    checks.check("ci/package.py, run with no K16 lease or with a token that holds no build slot, is refused for want "
                 "of the slot before its first build command",
                 all(isinstance(found[k], dict) and found[k]["outcome"][0] == "refused" and
                     "slot" in found[k]["outcome"][1] and found[k]["commands"] == []
                     for k in ("no lease", "a token that holds no slot")), "escape", detail=found)
    return found


class Stop(Exception):
    """A recorded command, stopped before it runs."""


def recorder(real, seen):
    """subprocess as a module sees it, with every build command, uv's, npm's, Node's or Cargo's, recorded with its
    environment and stopped before it runs; the reads the path makes for itself, version probes and npm's reading of
    its own configuration among them, run. Nothing of a fixture's that should be refused ever builds."""
    def named(argv):
        """argv as the tool it runs: npm where Node runs npm's npm-cli.js, as the place runs a verified npm."""
        argv = [str(a) for a in (argv if isinstance(argv, (list, tuple)) else [argv])]
        if Path(argv[0]).name == "node" and argv[1:2] and Path(argv[1]).name == "npm-cli.js":
            return ["npm", *argv[2:]]
        return [Path(argv[0]).name, *argv[1:]]

    def probe(argv):
        tool = named(argv)
        return (tool[0] not in ("uv", "npm", "node", "cargo") or tool[-1:] == ["--version"] or
                tool[:3] == ["npm", "config", "list"])

    def stopped(argv, **kwargs):
        env = kwargs.get("env") or os.environ
        seen.append({"command": [str(a) for a in argv], "tool": named(argv), "HOME": env.get("HOME"),
                     "UV_CACHE_DIR": env.get("UV_CACHE_DIR")})
        raise Stop(seen[-1]["tool"])

    class Popen(real.Popen):
        def __init__(self, argv, *args, **kwargs):
            if not probe(argv):
                stopped(argv, **kwargs)
            super().__init__(argv, *args, **kwargs)
    proxy = types.SimpleNamespace(**{k: getattr(real, k) for k in dir(real) if not k.startswith("__")})
    proxy.Popen = Popen
    proxy.run = lambda argv, *a, **k: real.run(argv, *a, **k) if probe(argv) else stopped(argv, **k)
    return proxy


def formal_env_fixture(checks, ctx, base):
    """ci/package.py, as the formal Python packaging path, under the precheck the case's stages pass: an environment
    whose uv cache is outside the controlled roots is refused before any command runs, and its commands get a HOME
    of the build's own, never the user's. Every command is stopped before it runs."""
    import package
    lr = ctx.lr
    repo = fixture_repo(base / "repo")
    # Never read: every command is stopped before it runs. ci/package.py asks only that the unit has its own lock.
    (repo / "plugins/alpha/uv.lock").write_text("version = 1\nrequires-python = \">=3.12\"\n", encoding="utf-8")
    outside = Path(ctx.cfg["controlled_root"]).parent / f"ext073-outside-{uuid.uuid4().hex[:8]}"
    found = {}
    for label, change in (("uv cache outside the controlled roots", {"UV_CACHE_DIR": str(outside)}),
                          ("the run's own environment", {})):
        seen = []
        proxy = recorder(subprocess, seen)
        out = base / ("out-" + label.replace(" ", "-").replace("'", ""))
        with mock.patch.object(package, "subprocess", proxy), mock.patch.object(lr, "subprocess", proxy), \
                mock.patch.dict(os.environ, {**ctx.env, **change}, clear=True):
            try:
                outcome = ["accepted", package.build(repo, "alpha", out)]
            except Stop as stop:
                outcome = ["stopped at its first command", str(stop)]
            except Exception as error:  # the refusal, or what else ended the build
                outcome = ["refused", f"{type(error).__name__}: {error}"]
        found[label] = {"outcome": outcome, "commands": seen}
    found["outside place created"] = outside.exists()
    home = Path(ctx.env.get("HOME", "/nonexistent")).resolve()
    tmp = Path(ctx.env["TMPDIR"]).resolve()
    cache = found["uv cache outside the controlled roots"]
    checks.check("ci/package.py refuses a Python build whose UV_CACHE_DIR points outside the controlled roots, "
                 "naming it, before any command runs", cache["outcome"][0] == "refused" and
                 "UV_CACHE_DIR" in cache["outcome"][1] and cache["commands"] == [] and
                 not found["outside place created"], "escape", detail=found)
    own = found["the run's own environment"]["commands"]
    checks.check("ci/package.py's commands get a HOME of the build's own, under the controlled TMPDIR, never the "
                 "user's", bool(own) and all(c["HOME"] and lr.within(c["HOME"], tmp) and Path(c["HOME"]).resolve() !=
                                             home for c in own), "escape", detail=found)
    return found


# A stand-in that records each run, with whether it was given a K16 lease, and prints a version.
FAKE = ("#!/bin/sh\necho \"$(basename \"$0\") $* lease=${{YUKI_V4_LEASE:+held}}\" >> \"$(dirname \"$0\")/calls\"\n"
        "echo {version}\n")


def toolchain_fixture(checks, ctx, base):
    """A node, an npm and a uv first on PATH, stand-ins that print the pinned versions. None is this host's
    registered toolchain or the approved digest: the run's own toolchain probe and the static web path refuse them
    before any runs, even for --version. On Linux, Node is approved only under the Node prefix the language lock
    names, never in another folder the host's roots register, as Cargo's."""
    lr = ctx.lr
    fake = base / "bin"
    fake.mkdir(parents=True)
    for name, version in (("node", "v" + ctx.lock["node"]["version"]), ("npm", ctx.lock["node"]["npm"]),
                          ("uv", "uv " + ctx.lock["python"]["uv"])):
        (fake / name).write_text(FAKE.format(version=version), encoding="utf-8")
        (fake / name).chmod(0o755)
    env = dict(ctx.env, PATH=f"{fake}{os.pathsep}{ctx.env.get('PATH', '')}")

    def calls():
        found = (fake / "calls").read_text(encoding="utf-8").splitlines() if (fake / "calls").exists() else []
        (fake / "calls").unlink(missing_ok=True)
        return found
    found = {}
    probe, error = attempt(lambda: probe_toolchains(ctx, env))
    found["the run's probe"] = {"approved": {n: (probe or {}).get(n, {}).get("approved") for n in ("node", "npm")},
                                "error": error, "calls": calls()}

    def stage():
        place = ctx.place("fake-node", env=env)
        try:
            return refusal(lr, lambda: lr.static_dist(ctx.root / FRONTEND, place.work / "dist", place, ctx.lock))
        except Exception as error:  # what the path did with the stand-ins, short of refusing them
            return "failed", f"{type(error).__name__}: {error}"
        finally:
            place.reclaim()
    outcome, error = attempt(stage)
    state, why = outcome or ("not run", error)
    found["the static web path"] = {"outcome": [state, str(why)[:600]], "calls": calls()}
    linux, error = attempt(lambda: linux_prefix(ctx, base / "linux"))
    found["Linux"] = linux or error
    ran = [line for side in ("the run's probe", "the static web path") for line in found[side]["calls"]
           if line.split()[0] in ("node", "npm")]
    checks.check("a node and an npm on PATH that print the pinned versions, but are neither this host's registered "
                 "toolchain nor the approved digest, are refused before either runs, even for --version: by the run's "
                 "own toolchain probe and by the static web path, naming node", ran == [] and
                 found["the run's probe"]["approved"] == {"node": False, "npm": False} and state == "refused" and
                 "node" in str(why) and "approved" in str(why), "node-server", detail=found)
    uv = [line for line in found["the run's probe"]["calls"] if line.split()[0] == "uv"]
    checks.check("a uv on PATH that prints the pinned version, but is not the digest the language lock approves, is "
                 "refused before it runs, even for --version", uv == [] and
                 (probe or {}).get("uv", {}).get("approved") is False, "node-server", detail=found)
    checks.check("on Linux, a node and an npm in Cargo's folder, which the host's roots also put on PATH, are not "
                 "approved; the same files under the Node prefix the language lock names are",
                 isinstance(linux, dict) and linux["in Cargo's folder"] == {"node": False, "npm": False} and
                 linux["under the Node prefix"] == {"node": True, "npm": True}, "node-server", detail=found)
    return found


# A stand-in that marks, in its own folder, that it ran, with whether it was given a K16 lease, and prints text.
MARK = ("#!/bin/sh\necho \"$(basename \"$0\") $* lease=${{YUKI_V4_LEASE:+held}}\" >> \"$(dirname \"$0\")/ran\"\n"
        "echo \"{text}\"\nexit {code}\n")


def tool_paths_fixture(checks, ctx, base):
    """Each approved tool is resolved to one absolute path once, verified, and exactly that path runs afterwards,
    whatever the working folder: a stand-in put first on PATH after uv is verified does not run, nor stand-ins that a
    relative PATH entry would find in a command's working folder or in the run's own, which hjw and Docker name by
    the K16 lease token; and an approved uv whose version probe fails is refused."""
    lr, uv = ctx.lr, "uv " + ctx.lock["python"]["uv"]

    def stand_ins(folder, code=0):
        folder.mkdir(parents=True)
        for name, text in (("uv", uv), ("npm", "{}"), ("node", "v" + ctx.lock["node"]["version"])):
            (folder / name).write_text(MARK.format(text=text, code=code), encoding="utf-8")
            (folder / name).chmod(0o755)
        return folder

    def ran(folder):
        return (folder / "ran").read_text(encoding="utf-8").splitlines() if (folder / "ran").exists() else []

    def later():
        place = ctx.place("tool-later", env=ctx.env)
        try:
            place.require(("uv",))
            fake = stand_ins(base / "later")
            place.env["PATH"] = f"{fake}{os.pathsep}{place.env['PATH']}"
            done = place.run(["uv", "--version"], place.work)
            return {"stdout": done["stdout"].strip(), "command": done["command"][:1], "stand_ins_ran": ran(fake)}
        finally:
            place.reclaim()

    def relative():
        # The run's folder as hjw and Docker lay it out, runs/<the run's lease token>/src, is the working folder of
        # the process that opens the place and runs its commands, with stand-ins under the entry's name there too.
        token = ctx.env["YUKI_V4_LEASE"]
        run = base / "runs" / token / "src"
        own = stand_ins(run / "fixture-bin")
        work = base / "relative"
        fake = stand_ins(work / "fixture-bin")
        back = os.getcwd()
        os.chdir(run)
        try:
            place = ctx.place("tool-relative", env=dict(ctx.env, PATH=f"fixture-bin{os.pathsep}{ctx.env['PATH']}"))
            try:
                found = {}
                found["uv"] = attempt(lambda: place.run(["uv", "--version"], work)["stdout"].strip())
                found["npm"] = attempt(lambda: place.npm_dirs(work))
                found["holding_the_token"] = attempt(lambda: sorted(
                    name for name, value in json.loads(place.run(
                        [sys.executable, "-I", "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
                        work)["stdout"]).items() if token in value))
                found["stand_ins_ran"] = ran(fake) + ran(own)
                found["children_path"] = place.env["PATH"].split(os.pathsep)
                # A path into the run's folder that a child's environment has come to hold.
                place.env["FIXTURE_RUN_FOLDER"] = str(run)
                started = work / "started-with-the-run-folder"
                state, why = refusal(lr, lambda: place.run(
                    [sys.executable, "-I", "-c", f"open({str(started)!r}, 'w').close()"], work))
                found["run_folder_given"] = {"outcome": state, "why": str(why)[:600] if state == "refused" else None,
                                             "started": started.exists()}
                return found
            finally:
                place.reclaim()
        finally:
            os.chdir(back)

    def failing():
        fake = stand_ins(base / "failing", code=7)
        lock = copy.deepcopy(ctx.lock)
        approved = lock["python"].setdefault("approved", {}).setdefault(lr.platform_key(), {})
        approved.update(uv_sha256=sha((fake / "uv").read_bytes()), source="this fixture's stand-in")
        place = ctx.place("tool-failing", env=dict(ctx.env, PATH=f"{fake}{os.pathsep}{ctx.env['PATH']}"))
        place.lock = lock
        try:
            outcome = refusal(lr, lambda: place.require(("uv",))["uv"])
            return {"outcome": [outcome[0], str(outcome[1])[:600]], "stand_ins_ran": ran(fake)}
        finally:
            place.reclaim()
    found = {label: attempt(action) for label, action in (("verified, then a stand-in first on PATH", later),
                                                         ("a relative PATH entry", relative),
                                                         ("an approved uv whose probe fails", failing))}
    after = found["verified, then a stand-in first on PATH"][0] or {}
    checks.check("once uv is verified, exactly that file runs: a stand-in put first on PATH afterwards does not",
                 after.get("stdout", "").startswith(uv) and after.get("stand_ins_ran") == [] and
                 Path(str((after.get("command") or [""])[0])).is_absolute(), "escape", detail=found)
    rel = found["a relative PATH entry"][0] or {}
    checks.check("a relative PATH entry is read against no folder, neither a command's working folder nor the run's "
                 "own, which hjw and Docker name by the lease token: stand-ins for uv, npm and node under that "
                 "entry's name in either never run, uv and npm run, and npm's folders are the real npm's",
                 bool(rel) and rel["stand_ins_ran"] == [] and str((rel["uv"][0] or "")).startswith(uv) and
                 isinstance(rel["npm"][0], dict) and
                 all(lr.within(path, ctx.cfg["env_root"]) for path in rel["npm"][0].values()), "escape", detail=found)
    checks.check("a place's children get no relative PATH entry, which each would read against its own working "
                 "folder, nor the run's folder in its place: their PATH is the run's absolute entries alone, in order",
                 bool(rel) and rel["children_path"] == [
                     entry for entry in ctx.env["PATH"].split(os.pathsep) if os.path.isabs(entry)], "escape",
                 detail=found)
    checks.check("a place opened in a run's folder named by the K16 lease token, as hjw and Docker name it, starts "
                 "its children with no variable that holds the token", bool(rel) and
                 rel["holding_the_token"] == ([], None), "escape", detail=found)
    given = rel.get("run_folder_given") or {}
    checks.check("a child whose environment has come to hold a path into the run's folder named by the lease token "
                 "is refused before it starts: a path that names the token hands a child the token",
                 given.get("outcome") == "refused" and "FIXTURE_RUN_FOLDER" in (given.get("why") or "") and
                 given.get("started") is False, "escape", detail=found)
    fail = found["an approved uv whose probe fails"][0] or {}
    checks.check("an approved uv whose version probe exits other than 0 is refused, though it prints the pinned "
                 "version; the probe ran as a stage's child, given no K16 lease", bool(fail) and
                 fail["outcome"][0] == "refused" and "7" in fail["outcome"][1] and
                 fail["stand_ins_ran"] == ["uv --version lease="] and "YUKI_V4_LEASE" in ctx.env, "escape",
                 detail=found)
    return {label: [value, error] for label, (value, error) in found.items()}


def linux_prefix(ctx, top):
    """Node and npm, as Linux finds them, under Cargo's folder and under the Node prefix of a host whose roots put
    both on PATH, approved as approve() judges them on linux-x86_64."""
    lr = ctx.lr
    cargo, prefix = top / "opt/cargo", top / "opt/node"
    files = {}
    for side, home in (("in Cargo's folder", cargo), ("under the Node prefix", prefix)):
        node, npm = home / "bin/node", home / "lib/node_modules/npm/bin/npm-cli.js"
        for file, text in ((node, "#!/bin/sh\n"), (npm, "#!/usr/bin/env node\n")):
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text, encoding="utf-8")
        files[side] = {name: {"path": str(path), "real": str(path.resolve()), "sha256": sha(path.read_bytes())}
                       for name, path in (("node", node), ("npm", npm))}
    platforms = dict(ctx.cfg["platforms"], linux={"path_prepend": [str(cargo / "bin"), str(prefix / "bin")]})
    cfg = dict(ctx.cfg, platform="linux", platforms=platforms)
    lock = copy.deepcopy(ctx.lock)
    lock["node"]["approved"]["linux-x86_64"] = dict(
        lock["node"]["approved"]["linux-x86_64"], prefix=str(prefix),
        npm_sha256=files["under the Node prefix"]["npm"]["sha256"])
    with mock.patch.object(lr, "platform_key", lambda: "linux-x86_64"):
        return {side: {name: entry.get("approved") for name, entry in lr.approve(found, lock, cfg).items()}
                for side, found in files.items()}


# A case of the lease fixture's: its evidence and its failure name its output folder, and the lease itself.
LEASE_CASE = '''"""The lease fixture's case: what it writes names its output folder, which the run's lease token names."""
import hashlib
import io
import os
import sys
import tarfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ci/v4"))
from case_kit import write  # noqa: E402


def add(pack, name, data):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    pack.addfile(info, io.BytesIO(data))


def archives(packs, output, lease):
    """A tool's archives: one whose member holds the token, one nested in another, one whose member the token names,
    one that cannot be read, one in a compression nothing here unpacks, and one that is clean."""
    packs.mkdir()
    with zipfile.ZipFile(packs / "leaky.zip", "w", zipfile.ZIP_DEFLATED) as pack:
        pack.writestr("log.txt", f"cwd {output}, lease {lease}\\n" * 4)
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w", zipfile.ZIP_DEFLATED) as pack:
        pack.writestr("deep.log", f"lease {lease}\\n" * 4)
    with tarfile.open(packs / "nested.tar.gz", "w:gz") as pack:
        add(pack, "inner.zip", inner.getvalue())
    with tarfile.open(packs / "named.tar.gz", "w:gz") as pack:
        add(pack, f"{lease}/note.txt", b"nothing else\\n")
    (packs / "broken.zip").write_bytes(b"PK\\x03\\x04" + b"not an archive" * 8)
    (packs / "packed.zst").write_bytes(b"\\x28\\xb5\\x2f\\xfd" + bytes(64))
    with zipfile.ZipFile(packs / "clean.zip", "w", zipfile.ZIP_DEFLATED) as pack:
        pack.writestr("ok.txt", "nothing to hide\\n")


def run(root, output):
    lease = os.environ["YUKI_V4_LEASE"]
    write(output, "paths.json", {"output": str(output), "lease": lease}, [])
    if os.environ.get("LEASE_FIXTURE_RAW"):
        # A tool's own log, written as it is under a name of the token's, beside a folder the public ID already
        # names, and a link to the log's folder.
        logs, public = output / "logs", "lease-" + hashlib.sha256(lease.encode()).hexdigest()[:12]
        (logs / lease).mkdir(parents=True)
        (logs / lease / "tool.log").write_text(f"cwd {output}, lease {lease}\\n", encoding="utf-8")
        (logs / public).mkdir()
        (logs / public / "earlier.log").write_text("written under the public ID\\n", encoding="utf-8")
        (logs / "latest").symlink_to(logs / lease)
        archives(output / "archives", output, lease)
        # A log the tool shares with a file outside the evidence, by a hard link, and a link to a place outside it.
        outside = root / "outside"
        (outside / lease).mkdir(parents=True)
        (outside / "shared.log").write_text(f"shared with the evidence, lease {lease}\\n", encoding="utf-8")
        os.link(outside / "shared.log", logs / "shared.log")
        (logs / "elsewhere").symlink_to(outside / lease)
    if os.environ.get("LEASE_FIXTURE_FAIL"):
        raise RuntimeError(f"stopped in {output} holding {lease}")
    return "report.json", {"status": "PASS", "output": str(output), "lease": lease}
'''


def lease_fixture(checks, ctx, base):
    """The K16 lease token is the slot's credential: no stage child gets it, and no evidence carries it. A nested
    ci/check.py, with a synthetic token that also names its output folder as hjw's runs/<token> does, passing and
    failing, leaves the token in none of its files and none of its output lines."""
    def child():
        # As on hjw, whose driver hands the run YUKI_CORE_TOOLS_DIR=runs/<token>/.yuki-core-tools.
        token = ctx.env["YUKI_V4_LEASE"]
        tools = base / "runs" / token / ".yuki-core-tools"
        place = ctx.place("lease", env=dict(ctx.env, YUKI_CORE_TOOLS_DIR=str(tools)))
        try:
            done = place.run([sys.executable, "-I", "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
                             place.work)
            seen = json.loads(done["stdout"])
            return {"lease_variable": "YUKI_V4_LEASE" in seen,
                    "variables_holding_the_token": sorted(k for k, v in seen.items() if token in v)}
        finally:
            place.reclaim()
    seen, error = attempt(child)
    checks.check("a stage's children do not get the K16 lease: YUKI_V4_LEASE, which this run holds, is stripped from "
                 "their environment, and so is any variable whose value holds its token, as YUKI_CORE_TOOLS_DIR on hjw",
                 "YUKI_V4_LEASE" in ctx.env and seen == {"lease_variable": False, "variables_holding_the_token": []},
                 "escape", detail={"run_holds_a_lease": "YUKI_V4_LEASE" in ctx.env, "child_sees": seen,
                                   "error": error})

    marker = uuid.uuid4().hex  # synthetic, shaped as a lease token; never this run's own

    def holds(path):
        """Whether an entry of the evidence holds the token: in its name, its link's target or its bytes."""
        if marker in path.name:
            return True
        if path.is_symlink():
            return marker in os.readlink(path)
        return path.is_file() and marker.encode() in path.read_bytes()

    def nested():
        copy = base / "root"
        for relative in ("ci/check.py", "ci/v4/case_kit.py"):
            (copy / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ctx.root / relative, copy / relative)
        (copy / "tests/cases").mkdir(parents=True)
        (copy / "tests/cases/LEASE-FIXTURE.py").write_text(LEASE_CASE, encoding="utf-8")
        found = {}
        for mode, flag in (("passing", {}), ("failing", {"LEASE_FIXTURE_FAIL": "1"}),
                           ("a tool's raw log", {"LEASE_FIXTURE_RAW": "1"})):
            out = base / "runs" / marker / mode.replace(" ", "-").replace("'", "") / "out"
            env = {k: v for k, v in ctx.env.items() if k != "YUKI_V4_LEASE"}
            env.update(YUKI_V4_LEASE=marker, **flag)
            done = subprocess.run([sys.executable, "-I", str(copy / "ci/check.py"), "LEASE-FIXTURE", "--out", str(out)],
                                  cwd=copy, env=env, capture_output=True, text=True, timeout=120)
            entries = [Path(folder, name) for folder, dirs, names in os.walk(out) for name in dirs + names]
            files = sorted(p.relative_to(out).as_posix() for p in entries if p.is_file() and not p.is_symlink())
            manifest = json.loads((out / "manifest.json").read_text()) if (out / "manifest.json").is_file() else {}
            found[mode] = {"exit_code": done.returncode, "status": manifest.get("status"), "files": files,
                           "run_id": manifest.get("run_id"), "host": manifest.get("host", "not recorded"),
                           "token_in": [p.relative_to(out).as_posix() for p in entries if holds(p)] +
                                       [stream for stream, text in (("stdout", done.stdout), ("stderr", done.stderr))
                                        if marker in text],
                           "earlier": next((Path(out, f).read_text() for f in files if f.endswith("/earlier.log")),
                                           None),
                           "failure": (out / "failure.txt").read_text()[-2000:] if (out / "failure.txt").is_file()
                           else None,
                           "links": sorted(p.relative_to(out).as_posix() for p in entries if p.is_symlink()),
                           "latest": os.path.relpath(os.path.realpath(out / "logs/latest"), os.path.realpath(out))
                           if os.path.lexists(out / "logs/latest") else None,
                           "outside": (copy / "outside/shared.log").read_text()
                           if (copy / "outside/shared.log").is_file() else None}
        return found
    found, error = attempt(nested)
    found = found or {}
    checks.check("a ci/check.py run whose output folder and environment hold its K16 lease token, passing or failing, "
                 "leaves the token in no file of its evidence and no line it prints: the manifest's command, the "
                 "report, failure.txt and what case_kit writes name a public run ID instead",
                 {"passing", "failing"} <= set(found) and all(
                     found[m]["token_in"] == [] and "manifest.json" in found[m]["files"]
                     for m in ("passing", "failing")) and
                 "failure.txt" in found["failing"]["files"], "escape", detail=found or error)
    ids = [found[m].get("run_id") for m in found]
    checks.check("each ci/check.py run's manifest records a run identity of its own, so a generator tells two runs "
                 "apart whatever their folders are called, and the K16 host its slot holder names it for",
                 len(ids) == 3 and all(re.fullmatch(r"[0-9a-f]{32}", str(i)) for i in ids) and len(set(ids)) == 3 and
                 all(found[m]["host"] == ctx.env.get("YUKI_V4_HOST") for m in found) and
                 bool(ctx.env.get("YUKI_V4_HOST")), "soft-guidance",
                 detail={m: {k: found[m].get(k) for k in ("run_id", "host")} for m in found} or error)
    raw = found.get("a tool's raw log", {})
    public_id = "lease-" + sha(marker.encode())[:12]
    moved = next((f for f in raw.get("files", []) if f.startswith(f"logs/{public_id}") and f.endswith("/tool.log")), "")
    checks.check("a file of the run's evidence that holds the lease token as a tool wrote it, in its bytes and in its "
                 "folder's name, is rewritten with the public run ID before anything is bundled, and the run fails "
                 "naming it: no raw file holding the token stays in the output hjw sends back, a folder the public ID "
                 "already names is kept as it was, and a link whose target holds the token is pointed at its "
                 "target's new name", bool(raw) and raw["token_in"] == [] and raw["exit_code"] != 0 and
                 raw["status"] == "FAIL" and bool(moved) and moved in (raw["failure"] or "") and
                 f"logs/{public_id}/earlier.log" in raw["files"] and raw["earlier"] == "written under the public ID\n",
                 "escape", detail=found or error)
    checks.check("redaction never writes through a file another name shares: a log hard-linked to a file outside the "
                 "evidence is replaced by a new file, the outside one left as it was; every name is settled before "
                 "any link is rewritten, so a link follows its own target to its new name, and a link to a place "
                 "outside the evidence, which cannot be rewritten safely, is withheld and named in the run's failure",
                 bool(raw) and bool(moved) and raw["latest"] == moved.rsplit("/", 1)[0] and
                 raw["outside"] == f"shared with the evidence, lease {marker}\n" and "logs/shared.log" in raw["files"]
                 and "logs/elsewhere" in (raw["failure"] or "") and "logs/elsewhere" not in raw["links"], "escape",
                 detail={k: raw.get(k) for k in ("latest", "links", "outside", "failure")} if raw else error)
    packs = {f.removeprefix("archives/") for f in raw.get("files", []) if f.startswith("archives/")}
    checks.check("an archive of the run's evidence is read member by member before anything is bundled: one whose "
                 "member, at any depth, holds the lease token in its bytes or its name, one that cannot be read "
                 "through, and one in a compression nothing here unpacks are withheld whole, each named in the run's "
                 "failure; a clean archive stays", bool(raw) and packs == {"clean.zip"} and all(
                     f"archives/{name}" in (raw["failure"] or "") for name in
                     ("leaky.zip", "nested.tar.gz", "named.tar.gz", "broken.zip", "packed.zst")),
                 "escape", detail={"archives": sorted(packs), "failure": raw.get("failure")} if raw else error)
    return found or error


def first_stage(host):
    """A measured host's first stage, as the receipts state it."""
    return (host.get("stages") or [None])[0] if "stages" in host else next(iter(host["runs"].values()))


def first_reading(host):
    """The first reading of a measured host's first measured category."""
    category = next(c for c in host["categories"].values() if c.get("status") == "measured")
    return next(iter(category["readings"].values()))


# Each claim the receipts must not make, as an edit of a copy of them: the edit, and the words its refusal names.
CLAIMS = {
    "a measured stage without its peak": (lambda r: first_stage(r["cards"]["DESK-001"]["hosts"]["mac"]).pop(
        "peak_observed"), "peak_observed"),
    "a pending value marked calibrated": (lambda r: r["cards"]["DESK-001"]["pending"][0].__setitem__(
        "status", "calibrated"), "pending"),
    "a measured host without its evidence": (lambda r: r["cards"]["CORE-061"]["hosts"]["mac"].__setitem__(
        "evidence", []), "evidence"),
    "EXT-072 removed from the receipts": (lambda r: r["cards"].pop("EXT-072"), "EXT-072"),
    "a category and host claimed measured without a reading": (
        lambda r: r["cards"]["CORE-061"]["hosts"]["hjw-linux"]["categories"]["core_target"].__setitem__(
            "readings", {}), "core_target"),
    "an evidence digest that is no SHA-256": (lambda r: r["cards"]["CORE-061"]["hosts"]["mac"]["evidence"][0].__setitem__(
        "sha256", "1a01193e"), "SHA-256"),
    "a reading from a file outside the host's evidence": (lambda r: first_reading(
        r["cards"]["DESK-001"]["hosts"]["mac"]).__setitem__("file", "{operator}/desk-001/elsewhere.json"), "evidence"),
    "a reading with no place in its file": (lambda r: first_reading(r["cards"]["CORE-061"]["hosts"]["mac"]).pop(
        "path"), "path"),
    "a stage that did not pass": (lambda r: first_stage(r["cards"]["EXT-072"]["hosts"]["mac"]).__setitem__(
        "status", "fail"), "pass"),
    "a host without the policy SHA-256 it was measured under": (
        lambda r: r["cards"]["DESK-001"]["hosts"]["hjw-linux"].pop("policy_sha256"), "policy"),
    "a card whose measured commit is its PR head": (lambda r: r["cards"]["CORE-061"].__setitem__(
        "measured_commit", r["cards"]["CORE-061"]["pr_head"]), "measured"),
    "a measured stage without its post_stage": (lambda r: first_stage(r["cards"]["DESK-001"]["hosts"]["mac"]).pop(
        "post_stage"), "post_stage"),
    # Astra's: the Mac's measurement copied under hjw's Linux host, its evidence and platform as they were.
    "a host measured on another host's platform": (lambda r: r["cards"]["EXT-072"]["hosts"].__setitem__(
        "hjw-linux", copy.deepcopy(r["cards"]["EXT-072"]["hosts"]["mac"])), "platform"),
    "a category its card does not own": (lambda r: (r["cards"]["EXT-072"]["owns"].append("core_target"),
                                                    r["cards"]["EXT-072"]["hosts"]["mac"]["categories"].__setitem__(
        "core_target", r["cards"]["EXT-072"]["hosts"]["mac"]["categories"]["ext_target"])), "owner"),
    "a category on a host both measured and pending": (lambda r: r["cards"]["DESK-001"]["pending"].append(
        {"what": "desktop_build on mac", "owner": "DESK-001", "status": "pending", "why": "a fixture's claim"}),
        "both"),
    # Astra r3 B3: the Mac's measurement relabelled as the Mac's Docker Linux, on linux-aarch64, its evidence as it was.
    "a host relabelled onto another platform than its evidence records": (
        lambda r: r["cards"]["EXT-072"]["hosts"].__setitem__("mac-linux", dict(
            copy.deepcopy(r["cards"]["EXT-072"]["hosts"]["mac"]), os="linux", arch="aarch64")), "records"),
    "a measured host whose evidence states no platform": (
        lambda r: r["cards"]["CORE-061"]["hosts"]["mac"].pop("platform_readings"), "platform"),
    "a measured host whose evidence records another host": (
        lambda r: next(read for read in r["cards"]["DESK-001"]["hosts"]["mac"]["platform_readings"]
                       if read["states"] == "host").__setitem__("value", "hjw"), "records"),
}


def calibration_fixture(checks, ctx):
    """Calibration inputs that claim a measurement they do not hold are refused, each naming what it lacks."""
    def compute():
        receipts = json.loads(blob(ctx.root, RECEIPTS))
        claims = {}
        for name, (edit, word) in CLAIMS.items():
            changed = copy.deepcopy(receipts)
            try:
                edit(changed)
            except (KeyError, IndexError, TypeError, StopIteration) as error:  # the receipts lack what it changes
                claims[name] = {"refused": False, "why": f"the edit cannot apply: {type(error).__name__}: {error}"}
                continue
            found = calibration_problems(changed)
            claims[name] = {"refused": any(word in problem for problem in found), "problems": found[:4]}
        claims["the committed receipts"] = calibration_problems(receipts)
        # The merge gate's Linux: the Mac's Docker platform, linux-aarch64, a host of its own beside the Mac, whose
        # evidence records that platform, as a run there would: the Mac's own evidence is no Docker receipt.
        docker = copy.deepcopy(receipts)
        docker["cards"]["CORE-061"]["hosts"]["mac-linux"] = dict(
            copy.deepcopy(receipts["cards"]["CORE-061"]["hosts"]["mac"]), os="linux", arch="aarch64")
        for read in docker["cards"]["CORE-061"]["hosts"]["mac-linux"]["platform_readings"]:
            if read["states"] == "platform":
                read["value"] = "Linux-6.10.14-linuxkit-aarch64-with-glibc2.41"
        wrong = copy.deepcopy(docker)
        wrong["cards"]["CORE-061"]["hosts"]["mac-linux"]["arch"] = "x86_64"
        claims["the Mac's Docker Linux"] = {
            # As yuki-core's roots name each host's platforms: the Mac's Docker one by its architecture.
            "names": {"the Mac": host_id({"name": "mac", "platform": "macos"}),
                      "the Mac's Docker Linux": host_id({"name": "mac", "platform": "linux-aarch64"}),
                      "hjw's Linux": host_id({"name": "hjw", "platform": "linux"})},
            "platforms": {"the Mac": os_arch({"os": "darwin", "arch": "arm64"}),
                          "the Mac's Docker Linux": os_arch({"os": "linux", "arch": "aarch64"}),
                          "hjw's Linux": os_arch({"os": "linux", "arch": "x86_64"})},
            "receipt on linux-aarch64": calibration_problems(docker),
            "receipt on x86_64": calibration_problems(wrong)}
        return claims
    claims, error = attempt(compute)
    claims = claims or {}
    for name in CLAIMS:
        checks.check(f"calibration receipts claiming {name} are refused, naming it",
                     claims.get(name, {}).get("refused") is True, "soft-guidance", detail=claims.get(name) or error)
    docker = claims.get("the Mac's Docker Linux") or {}
    checks.check("the Mac's Docker platform, the merge gate's linux-aarch64, is a host of its own: mac-linux beside "
                 "mac and hjw-linux, whose receipt is checked against linux-aarch64 and refused on another platform",
                 bool(docker) and docker["names"] == {"the Mac": "mac", "the Mac's Docker Linux": "mac-linux",
                                                      "hjw's Linux": "hjw-linux"} and
                 docker["platforms"] == {"the Mac": "macos-arm64", "the Mac's Docker Linux": "linux-aarch64",
                                         "hjw's Linux": "linux-x86_64"} and
                 docker["receipt on linux-aarch64"] == [] and
                 any("platform" in problem for problem in docker["receipt on x86_64"]), "soft-guidance",
                 detail=docker or error)
    checks.check("the committed receipts claim nothing they do not hold", claims.get("the committed receipts",
                 ["not run"]) == [], "soft-guidance", detail=claims.get("the committed receipts") or error)
    return claims or error


def snapshot_fixture(checks, ctx, base):
    """A checkout without git, as hjw's snapshot under runs/<id>: its source identity is the snapshot's own, verified
    file by file against .yuki-source.json as yuki-core's ci/source.py verifies it, and a snapshot changed after it
    was made has none."""
    def make(top):
        (top / "ci").mkdir(parents=True)
        (top / "ci/a.py").write_text("A = 1\n", encoding="utf-8")
        (top / "README.md").write_text("fixture\n", encoding="utf-8")
        files = {name: sha((top / name).read_bytes()) for name in ("README.md", "ci/a.py")}
        (top / ".yuki-source.json").write_text(json.dumps({
            "commit": "1" * 40, "branch": "fixture", "dirty": False, "files": files,
            "tree_sha256": sha(json.dumps(files, sort_keys=True).encode())}), encoding="utf-8")
        return top
    found = {}
    whole = make(base / "whole")
    found["whole"] = attempt(lambda: source_commit(whole))
    changed = make(base / "changed")
    (changed / "ci/a.py").write_text("A = 2\n", encoding="utf-8")
    found["changed"] = attempt(lambda: source_commit(changed))
    identity = found["whole"][0]
    checks.check("a checkout without git, as hjw's snapshot, takes the snapshot's verified identity as its source: "
                 "the commit and tree its .yuki-source.json name, once every file matches",
                 isinstance(identity, dict) and identity.get("commit") == "1" * 40 and
                 identity.get("tree_sha256") and identity.get("kind") == "verified snapshot", "soft-guidance",
                 detail=found)
    checks.check("a snapshot whose files changed after it was made has no source identity: the run says why",
                 found["changed"][0] is None and "hash mismatch" in str(found["changed"][1]), "soft-guidance",
                 detail=found)

    # Astra r3 B4: a git checkout and the snapshot yuki-core's runner makes of it, of one commit, name one source.
    def snapshot_of(repo, top, edit=None):
        """What ci/windows.py sends of repo: the files git lists, as ci/source.py lists them, with .yuki-source.json
        naming the checkout's commit and the tree of the files sent; edit changes a file before the record is made."""
        listed = subprocess.run(["git", "-C", str(repo), "ls-files", "--cached", "--others", "--exclude-standard",
                                 "-z"], capture_output=True, check=True).stdout.decode().split("\0")
        for name in sorted(set(listed) - {""}):
            (top / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(repo / name, top / name)
        if edit:
            edit(top)
        files = {name: sha((top / name).read_bytes()) for name in sorted(set(listed) - {""})}
        commit = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                                check=True).stdout.strip()
        (top / ".yuki-source.json").write_text(json.dumps({
            "commit": commit, "branch": "fixture", "dirty": False, "files": files,
            "tree_sha256": sha(json.dumps(files, sort_keys=True).encode())}), encoding="utf-8")
        return top
    repo = base / "checkout"
    (repo / "ci").mkdir(parents=True)
    (repo / "ci/a.py").write_text("A = 1\n", encoding="utf-8")
    (repo / "README.md").write_text("fixture\n", encoding="utf-8")
    git_commit(repo)
    found["checkout"] = attempt(lambda: source_commit(repo))
    found["its snapshot"] = attempt(lambda: source_commit(snapshot_of(repo, base / "sent")))
    found["a snapshot of another tree"] = attempt(lambda: source_commit(snapshot_of(
        repo, base / "sent-other", lambda top: (top / "ci/a.py").write_text("A = 3\n", encoding="utf-8"))))
    (repo / "ci/a.py").write_text("A = 4\n", encoding="utf-8")
    found["the checkout, changed"] = attempt(lambda: source_commit(repo))

    def named(label):
        identity = found[label][0] or {}
        return {k: identity.get(k) for k in ("commit", "tree_sha256", "dirty")}
    checkout, sent, other = named("checkout"), named("its snapshot"), named("a snapshot of another tree")
    checks.check("a git checkout and the snapshot yuki-core's runner makes of it name one source, which both can "
                 "prove: the commit, and the tree digest ci/source.py gives a snapshot, here from the commit's own git "
                 "objects; a snapshot of another tree claiming the same commit names another tree",
                 bool(HEX40.fullmatch(str(checkout["commit"]))) and bool(HEX64.fullmatch(str(checkout["tree_sha256"])))
                 and checkout == sent and checkout["dirty"] is False and other["commit"] == checkout["commit"] and
                 bool(HEX64.fullmatch(str(other["tree_sha256"]))) and other["tree_sha256"] != checkout["tree_sha256"],
                 "soft-guidance", detail=found)
    checks.check("a git checkout whose files differ from its commit says so: its source is dirty",
                 named("the checkout, changed")["dirty"] is True, "soft-guidance", detail=found)
    return {k: [v[0], str(v[1]) if v[1] else None] for k, v in found.items()}


def stderr_fixture(checks, ctx):
    """A side's stderr, read by the wire: an agreement receipt counts only as a whole line of its own, never as the
    end of a diagnostic line too long to keep whole."""
    import handshake_wire
    receipt = json.dumps({"id": 1, "accepted": {"namespace": "fixture"}}).encode()
    long = b"x" * (2 * handshake_wire.KEEP) + receipt + b"\n"

    async def count(data):
        stream = asyncio.StreamReader()
        stream.feed_data(data)
        stream.feed_eof()
        reader = handshake_wire.Stderr(stream)
        await reader.text()
        return reader.count
    found = {}
    for label, data in (("a long diagnostic line ending in a receipt's shape", long),
                        ("the same, then a receipt on a line of its own", long + receipt + b"\n"),
                        ("a receipt on a line of its own", receipt + b"\n")):
        found[label], error = attempt(lambda: asyncio.run(count(data)))
        found[label] = found[label] if error is None else error
    checks.check("the wire counts an agreement receipt only as a whole line of its own: the end of a diagnostic line "
                 "longer than it keeps whole, though shaped as one, is no receipt", found == {
                     "a long diagnostic line ending in a receipt's shape": 0,
                     "the same, then a receipt on a line of its own": 1, "a receipt on a line of its own": 1},
                 "stdio-log", detail=found)
    return found


def fixtures(checks, ctx):
    """Every fixture in one K16 stage of its own, its place reclaimed after it."""
    def work(place, base=None):
        base = base or place.work
        return {"workers": worker_fixtures(checks, ctx, place, base),
                "dist": dist_fixtures(checks, ctx, base / "dist"),
                "escape": escape_fixtures(checks, ctx, base / "escape"),
                "soft": soft_fixture(checks, ctx, base / "soft"),
                "desktop": desktop_fixture(checks, ctx, base / "desktop"),
                "verdict": verdict_fixture(checks, ctx, base / "verdict"),
                "processes": process_fixture(checks, ctx, base / "processes"),
                "package": package_fixture(checks, ctx, base / "package"),
                "formal_env": formal_env_fixture(checks, ctx, base / "formal-env"),
                "packaging": packaging_fixture(checks, ctx, base / "packaging"),
                "toolchain": toolchain_fixture(checks, ctx, base / "toolchain"),
                "tool_paths": tool_paths_fixture(checks, ctx, base / "tool-paths"),
                "lease": lease_fixture(checks, ctx, base / "lease"),
                "snapshot": snapshot_fixture(checks, ctx, base / "snapshot"),
                "stderr": stderr_fixture(checks, ctx),
                "calibration": calibration_fixture(checks, ctx)}
    started, error = attempt(lambda: ctx.place("fixtures", scope=(TEMPLATE, FRONTEND, CONNECTOR)))
    if error:  # no place to run them in: each fixture's checks still run, in a folder of their own, and fail
        checks.check("the fixtures run as a K16 stage of their own", False, detail=error)
        with tempfile.TemporaryDirectory(prefix="ext073-fixtures-") as folder:
            return None, work(None, Path(folder).resolve())
    return ctx.lr.run_stage(ctx.budget, ctx.policy, started, work, ctx.meter, category="python_build")


# ---------------------------------------------------------------- allowlist and calibration


def allowlist_section(checks, ctx):
    lr = ctx.lr
    found = lr.server_runtimes(ctx.root, ctx.lock)
    checks.equal("every plugin program and Python entry point runs on Rust 1.96.0 or CPython 3.12", found["problems"],
                 [], "node-server")
    checks.check("the admin-web front end is the repository's only package.json: private, with a build script alone "
                 "and no runtime dependency, entry point or server", [p["path"] for p in found["package_json"]] ==
                 [FRONTEND + "/package.json"] and all(p["allowed"] for p in found["package_json"]), "node-server",
                 detail=found["package_json"])
    checks.check("no catalog unit or image is a Node runtime", set(found["ecosystems"]) <= {"python", "rust", "oci"} and
                 not found["node_images"], "node-server",
                 detail={"ecosystems": found["ecosystems"], "images": found["node_images"]})
    with tempfile.TemporaryDirectory(prefix="ext073-allowlist-", dir=ctx.env["TMPDIR"]) as folder:
        fake = Path(folder)
        plugin = fake / "plugins/js-server"
        plugin.mkdir(parents=True)
        (plugin / "plugin.toml").write_text('id = "js-server"\nversion = "0.1.0"\nprogram = "yuki-js-server"\n',
                                            encoding="utf-8")
        (plugin / "package.json").write_text(json.dumps({"name": "yuki-js-server", "bin": {
            "yuki-js-server": "index.js"}, "scripts": {"start": "node index.js"}}), encoding="utf-8")
        (fake / "catalog").mkdir()
        planted = lr.server_runtimes(fake, ctx.lock)
    checks.check("a plugin whose program is a Node package's bin is found, as is its package.json",
                 planted["problems"] and any(not p["allowed"] for p in planted["package_json"]), "node-server",
                 detail=planted)
    ctx.evidence["server-runtime-allowlist.json"] = {"card": CARD, "allowed": ctx.lock["server_runtimes"],
                                                     **found, "planted_node_server": planted}


# The Phase 0 cards whose receipts the proposal joins; with this card's own, the four owners the policy names.
REQUIRED_CARDS = ("CORE-061", "EXT-072", "DESK-001")
# Each host the receipts name, by its platform; and each category, by the one card that measures it. mac-linux is
# the Mac's Docker Linux, the merge gate since 2026-12-07; hjw's hosts keep the measurements made there.
PLATFORMS = {"win-linux": ("linux", "x86_64"), "mac": ("macos", "arm64"), "mac-linux": ("linux", "aarch64"), "hjw-linux": ("linux", "x86_64"),
             "hjw-windows": ("windows", "x86_64")}
OWNERS = {"core_target": "CORE-061", "ext_target": "EXT-072", "desktop_build": "DESK-001",
          "python_build": "EXT-073", "web_build": "EXT-073", "shared_cache_and_temp": "EXT-073"}
# A stage's four K16 observations, each a reading of its evidence.
OBSERVED = ("pre_stage", "peak_observed", "post_stage", "post_cleanup")
HEX40, HEX64 = re.compile(r"[0-9a-f]{40}"), re.compile(r"[0-9a-f]{64}")
# The words a record's own status takes for a stage that passed: K16's, DESK-001's, and devrun's exit code.
PASS_WORDS = ("pass", "green", 0)


def reading_problems(where, value, files, kind=int):
    """Why a reading cannot be checked: no value of its kind, a file outside the host's evidence, or no place in it."""
    if not isinstance(value, dict):
        return [f"{where}: no reading"]
    problems = []
    if not isinstance(value.get("value"), kind) or isinstance(value.get("value"), bool):
        problems.append(f"{where}: its value {value.get('value')!r} is not a {getattr(kind, '__name__', 'value')}")
    if value.get("file") not in files:
        problems.append(f"{where}: read from {value.get('file')!r}, which is not among the host's evidence")
    paths = value.get("paths") if value.get("derived") == "difference" else [value.get("path")]
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p.startswith("/") for p in paths):
        problems.append(f"{where}: no path to its place in its file")
    return problems


def policy_problems(where, host, files):
    """A host's policy SHA-256, with the reading it comes from: a file of its evidence, or a commit's file by git."""
    digest, read = host.get("policy_sha256"), host.get("policy_reading")
    if not HEX64.fullmatch(str(digest)):
        return [f"{where}: no policy SHA-256 it was measured under"]
    if not isinstance(read, dict) or read.get("value") != digest:
        return [f"{where}: no policy reading that holds its policy SHA-256"]
    if "repo" in read:
        return [] if HEX40.fullmatch(str(read.get("commit"))) and read.get("file") else [
            f"{where}: a policy reading from git that names no commit and file"]
    return reading_problems(f"{where} policy", read, files, str)


# How a platform reading names an OS and a machine: a platform.platform() string's first part and its machine part,
# or an OS name and an architecture on their own, as DESK-001's record writes them.
SYSTEMS = {"macos": "macos", "darwin": "macos", "linux": "linux", "windows": "windows"}
MACHINES = {"arm64": "arm64", "aarch64": "aarch64", "x86_64": "x86_64", "amd64": "x86_64", "x64": "x86_64"}


def recorded(readings):
    """The hosts and the platforms, as os-machine, that a host's platform readings state its evidence ran on."""
    def value(states):
        return [str(r.get("value")).lower() for r in readings if isinstance(r, dict) and r.get("states") == states]
    platforms = set()
    for text in value("platform"):
        parts = text.split("-")
        platforms.add(f"{SYSTEMS.get(parts[0])}-{next((MACHINES[p] for p in parts if p in MACHINES), None)}")
    systems, machines = value("os"), value("arch")
    if systems or machines:
        platforms.add(f"{SYSTEMS.get(systems[0]) if len(systems) == 1 else None}-"
                      f"{MACHINES.get(machines[0]) if len(machines) == 1 else None}")
    return set(value("host")), platforms


def platform_problems(where, name, host, files):
    """A measured host is bound to the host and platform its evidence records: each platform reading a string of a
    file of its evidence, at least one stating its platform, and every one stating this host and its platform."""
    readings = host.get("platform_readings") or []
    if not readings:
        return [f"{where}: its evidence states no platform: it has no platform_readings"]
    problems = []
    for read in readings:
        problems += reading_problems(f"{where} platform", read, files, str)
        if not isinstance(read, dict) or read.get("states") not in ("host", "platform", "os", "arch"):
            problems.append(f"{where}: a platform reading that states neither a host, a platform, an OS nor a machine")
    hosts, platforms = recorded(readings)
    want = "-".join(PLATFORMS.get(name, ("unknown", "host")))
    if platforms != {want}:
        problems.append(f"{where}: its evidence records the platform {sorted(platforms) or 'of nothing'}, not "
                        f"{name}'s {want}")
    if hosts - {name.split("-")[0]}:
        problems.append(f"{where}: its evidence records the host {sorted(hosts)}, not {name.split('-')[0]}")
    return problems


def host_problems(where, name, host, owns, measured_commit):
    """Why a measured host claims more than it holds."""
    problems = []
    evidence = host.get("evidence") or []
    if not evidence:
        problems.append(f"{where}: measured without its evidence")
    problems += [f"{where}: the evidence {e.get('file')} has no SHA-256 digest" for e in evidence
                 if not HEX64.fullmatch(str(e.get("sha256")))]
    files = {e.get("file") for e in evidence}
    source = host.get("source") or {}
    if not (HEX40.fullmatch(str(source.get("commit"))) or HEX64.fullmatch(str(source.get("snapshot_sha256")))):
        problems.append(f"{where}: no measured source, by commit or snapshot")
    elif source.get("commit") and source["commit"] != measured_commit:
        problems.append(f"{where}: measured at {source['commit'][:8]}, not at the card's measured commit "
                        f"{str(measured_commit)[:8]}")
    for read in host.get("source_readings") or [None]:
        problems += reading_problems(f"{where} source", read, files, str)
    problems += policy_problems(where, host, files)
    problems += platform_problems(where, name, host, files)
    stages = host.get("stages") or []
    if not stages:
        problems.append(f"{where}: measured without a stage")
    for stage in stages:
        at = f"{where} {stage.get('name')}"
        if stage.get("status") != "pass":
            problems.append(f"{at}: a stage that did not pass, {stage.get('status')!r}")
        words = stage.get("status_readings") or []
        if not words or any(not isinstance(w, dict) or w.get("value") not in PASS_WORDS for w in words):
            problems.append(f"{at}: no status reading shows the stage passed")
        for word in words:
            problems += reading_problems(f"{at} status", word, files, (str, int))
        for key in OBSERVED:
            problems += ([f"{at}: measured without {key}"] if key not in stage else
                         reading_problems(f"{at} {key}", stage[key], files))
    categories = host.get("categories") or {}
    problems += [f"{where}: {name}, which the card measures, is neither measured nor pending" for name in owns
                 if name not in categories]
    for name, category in categories.items():
        if category.get("status") == "measured":
            if not category.get("readings"):
                problems.append(f"{where} {name}: measured without a reading")
            for label, read in (category.get("readings") or {}).items():
                problems += reading_problems(f"{where} {name} {label}", read, files)
        elif category.get("status") != "pending" or not category.get("why"):
            problems.append(f"{where} {name}: neither measured with its readings nor pending with a reason")
    return problems


def calibration_problems(receipts, required=REQUIRED_CARDS):
    """Why receipts claim more than they hold: a Phase 0 card left out; a card with no measured commit apart from its
    merge and PR head; a category its card does not own, or a host on another host's platform; a measured host
    without evidence digests, a measured source, the policy it ran under, a stage that passed with its four
    observations, or a reading that can be checked, at a JSON path of a file of its evidence, for each category the
    card measures there; a category both measured and pending on one host; a pending entry with no reason or marked
    calibrated."""
    cards = receipts.get("cards") or {}
    problems = [f"the receipts leave out {card}: the proposal joins every Phase 0 card's measurement"
                for card in required if card not in cards]
    for card, entry in cards.items():
        problems += [f"{card}: its {key} is no commit" for key in ("pr_head", "merge_commit", "measured_commit")
                     if not HEX40.fullmatch(str(entry.get(key)))]
        if not entry.get("owns"):
            problems.append(f"{card}: names no category it measures")
        problems += [f"{card}: claims {name}, whose owner is {OWNERS.get(name, 'no card')}"
                     for name in entry.get("owns") or [] if OWNERS.get(name) != card]
        hosts = entry.get("hosts") or {}
        if not any(h.get("status") == "measured" for h in hosts.values()):
            problems.append(f"{card}: no host measured")
        pending = {item.get("what") for item in entry.get("pending", [])}
        for name, host in hosts.items():
            where = f"{card} {name}"
            if name not in PLATFORMS:
                problems.append(f"{where}: a host the receipts do not know, so no platform to check it against")
            elif (host.get("os"), host.get("arch")) != PLATFORMS[name]:
                problems.append(f"{where}: measured on the platform {host.get('os')}-{host.get('arch')}, not the "
                                f"host's own {'-'.join(PLATFORMS[name])}")
            for category, state in (host.get("categories") or {}).items():
                if OWNERS.get(category) != card:
                    problems.append(f"{where}: {category}, whose owner is {OWNERS.get(category, 'no card')}, "
                                    f"not {card}")
                if state.get("status") == "measured" and f"{category} on {name}" in pending:
                    problems.append(f"{where}: {category} both measured and pending")
            if host.get("status") == "measured":
                problems += host_problems(where, name, host, entry.get("owns") or [], entry.get("measured_commit"))
            elif host.get("status") in ("pending", "dropped"):
                problems += [] if host.get("why") else [f"{where}: {host['status']} without a reason"]
            else:
                problems.append(f"{where}: status {host.get('status')!r}")
        for item in entry.get("pending", []):
            if item.get("status") != "pending" or not item.get("why"):
                problems.append(f"{card} pending {item.get('what')!r}: not pending with a reason")
    return problems


# The stages whose numbers calibrate the policy; a receipt is measured only when both backend stages passed whole.
FORMAL = ("python", "python-connector")
# The categories this card measures for the proposal, and from which stages: the formal build stages, never the
# fixtures, which build variants and stand-ins the formal path never would.
OWNS = ("python_build", "shared_cache_and_temp")
SAMPLING = "the formal build stages python and python-connector; the fixtures stage is not sampled"


def host_id(cfg):
    """The host as the receipts name it: mac for the Mac's own macOS, else the host and its platform's system, as
    mac-linux for the Mac's Docker Linux, whose platform yuki-core's roots name linux-aarch64, and hjw-linux for hjw's
    Linux."""
    system = cfg["platform"].split("-")[0]
    return "mac" if (cfg["name"], system) == ("mac", "macos") else f"{cfg['name']}-{system}"


def os_arch(context):
    """The platform as the policy's refs name it: macos-arm64, linux-aarch64 or linux-x86_64, the machine as the
    system names it."""
    system = {"darwin": "macos"}.get(context["os"], context["os"])
    machine = {"amd64": "x86_64"}.get(context["arch"].lower(), context["arch"].lower())
    return f"{system}-{machine}"


def own_receipt(ctx):
    """This run's own stages, as the other cards' receipts state theirs: measured only when the Python and connector stages each passed K16 by its verdict and every check of its section passed."""
    runs = {}
    for name, record in ctx.stages.items():
        if name == "fixtures":
            continue
        rows = record.get("categories") or []
        stage_keys = ("pre_stage", "peak_observed", "sampler_peak_observed", "post_stage", "post_cleanup")
        runs[name] = {**{k: record.get(k) for k in stage_keys},
                      "seconds": record.get("seconds"), "status": record["verdict"]["status"],
                      "category": record["verdict"]["category"],
                      "category_peak": record["verdict"]["soft"].get(record["verdict"]["category"], {}).get("peak"),
                      "shared_cache_and_temp": {"pre": rows[0]["categories"].get("shared_cache_and_temp")
                                                if rows else None,
                                                "post_cleanup": rows[-1]["categories"].get("shared_cache_and_temp")
                                                if rows else None},
                      "cache_before_bytes": record["place"].get("cache_before_bytes"),
                      "cache_growth_bytes": record["place"].get("cache_growth_bytes")}
    whole = getattr(ctx, "whole", {})
    passed = set(runs) >= set(FORMAL) and all(runs[n]["status"] == "pass" and whole.get(n) for n in FORMAL)
    categories = {}
    for category in OWNS:
        readings = {f"{name}_peak": {"value": ctx.stages[name]["verdict"]["soft"][category]["peak"],
                                     "file": "k16-stages.json", "path": f"/stages/{name}/verdict/soft/{category}/peak"}
                    for name in FORMAL if name in ctx.stages and
                    isinstance(ctx.stages[name]["verdict"]["soft"].get(category, {}).get("peak"), int)}
        categories[category] = ({"status": "measured", "readings": readings, "sampling_scope": SAMPLING}
                                if readings else {"status": "pending", "why": "no formal stage of this run "
                                                                              "measured it"})
    return {"status": "measured" if passed else "failed", "host": ctx.cfg["name"], "host_id": host_id(ctx.cfg),
            "os": ctx.context["os"], "arch": ctx.context["arch"], "os_arch": os_arch(ctx.context),
            "source": ctx.context.get("source"), "policy_sha256": ctx.context.get("policy_sha256"),
            "evidence": "this run's k16-stages.json, whose SHA-256 its manifest.json records", "runs": runs,
            "categories": categories}


def calibration_section(checks, ctx):
    receipts = json.loads(blob(ctx.root, RECEIPTS))
    policy = ctx.policy
    # Once yuki-core applies the proposal, the policy a run reads is the one calibrated from the receipts.
    taken, calibrated = receipts["policy"]["sha256"], (receipts["policy"].get("calibrated") or {}).get("sha256")
    checks.check("this run reads the policy the receipts were taken under, or the one yuki-core calibrated from them, "
                 "by SHA-256", ctx.context["policy_sha256"] in (taken, calibrated),
                 detail=f"{ctx.context['policy_sha256']} is neither {taken} nor {calibrated}")
    checks.check("every category of the policy stays soft guidance with no quota, and H and W are unchanged",
                 all(set(c) == {"label", "soft_guidance_bytes"} for c in policy["categories"].values()) and
                 (policy["hard_limit_bytes"], policy["warning_bytes"]) == (3221225472, 2684354560),
                 detail=policy["categories"])
    cards = receipts["cards"]
    core061 = cards.get("CORE-061", {})
    checks.check("each card names the commit its evidence was measured at apart from its merge commit and PR head: "
                 "CORE-061 measured f8048485, which both its hosts' manifests record, not its PR head c5a83c36",
                 core061.get("measured_commit") == "f8048485cbff82b569a5adffe92e271a01af7eed" and
                 core061.get("pr_head", "").startswith("c5a83c36") and
                 all({"measured_commit", "merge_commit", "pr_head"} <= set(entry) for entry in cards.values()),
                 "soft-guidance", detail={c: {k: e.get(k) for k in ("measured_commit", "merge_commit", "pr_head")}
                                          for c, e in cards.items()})
    hosts = [(c, n, h) for c, e in cards.items() for n, h in e["hosts"].items() if h["status"] == "measured"]
    checks.check("each measured host keeps the policy SHA-256 it was measured under, whatever the proposal moves",
                 all(len(str(h.get("policy_sha256", ""))) == 64 for _, _, h in hosts), "soft-guidance",
                 detail={f"{c} {n}": h.get("policy_sha256") for c, n, h in hosts})
    ext072 = cards.get("EXT-072", {}).get("hosts", {}).get("hjw-linux", {})
    peaks = [f.get("peak_observed") for f in receipts["switch"]["findings"] if f["card"] == "EXT-072"]
    checks.check("EXT-072's ext_target on hjw-linux stays pending: its Linux record holds only the whole host's cold "
                 "peak, 3,049,787,392, which stays as evidence for the switch rule",
                 ext072.get("categories", {}).get("ext_target", {}).get("status") == "pending" and
                 bool(ext072["categories"]["ext_target"].get("why")) and peaks == [3049787392], "soft-guidance",
                 detail={"ext_target": ext072.get("categories", {}).get("ext_target"), "switch_peaks": peaks})
    own = own_receipt(ctx)
    merged = {"card": CARD, "status": "proposal", "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "rule": "soft_guidance stays guidance and only H is a hard line; a value no run measured stays pending",
              "context": {**ctx.context, "toolchains": getattr(ctx, "toolchains", None)}, "policy": receipts["policy"],
              "readings": receipts.get("readings"),
              "cards": {**receipts["cards"], CARD: {"repo": "yuki-extensions", "source": ctx.context["source"],
                                                    "owns": list(OWNS), "hosts": {own["host_id"]: own}}},
              "switch": receipts["switch"], "pending": [item for entry in receipts["cards"].values()
                                                        for item in entry.get("pending", [])]}
    checks.equal("this run's stages are measured and pass, so its receipt joins the other three cards'",
                 own["status"], "measured")
    problems = calibration_problems(receipts)
    checks.check("the proposal joins the four Phase 0 cards' measurements, CORE-061, EXT-072, DESK-001 and this "
                 "run's, and the receipts claim nothing they do not hold", set(merged["cards"]) ==
                 {*REQUIRED_CARDS, CARD} and problems == [] and own["status"] == "measured" and
                 all(own["categories"][c]["status"] == "measured" for c in OWNS), "soft-guidance",
                 detail={"problems": problems, "own": {c: own["categories"][c]["status"] for c in OWNS}})
    ctx.evidence["phase0-calibration.json"] = merged


# ---------------------------------------------------------------- the run


def run(root, output):
    checks = Checks()
    sys.path[:0] = [str(root / "ci/v4"), str(root / "ci")]
    ctx = types.SimpleNamespace(root=root, output=output, evidence={name: {"card": CARD, "status": "not reached"}
                                                                    for name in EVIDENCE}, stages={}, lr=None, whole={})
    slot = None
    try:
        slot = held_slot(root, CARD)  # before any build command
        tools = core()
        ctx.workspace = tools.workspace
        ctx.budget = budget = tools.budget
        ctx.policy, ctx.roots = budget.load_policy(), budget.load_roots()
        ctx.cfg = budget.host(ctx.roots, None, tools.workspace)
        ctx.env = dict(os.environ)
        ctx.context = {"os": platform.system().lower(), "arch": platform.machine(), "host": ctx.cfg["name"],
                       "platform": ctx.cfg["platform"], "source": source_identity(root),
                       "core_tools": tools.lock["commit"],
                       "policy_path": "YUKI_V4_POLICY_PATH, loaded from yuki-core at the commit core_tools pins",
                       "policy_sha256": sha(Path(os.environ["YUKI_V4_POLICY_PATH"]).read_bytes()),
                       "roots_sha256": sha(Path(os.environ["YUKI_V4_ROOTS_PATH"]).read_bytes()),
                       "repos": sorted(ctx.cfg["repos"])}
        checks.equal("the policy this run reads is the one ci/v4/core-tools.lock.json pins",
                     ctx.context["policy_sha256"], tools.lock["files"]["ci/v4/budget-policy.json"])
        with checks.judged("the language runner", "real-worker"):
            import language_runner as lr
            ctx.lr = lr
            ctx.place = lambda name, **kw: ctx.lr.Place(budget, ctx.cfg, ctx.policy, ctx.lock, name,
                                                        kw.pop("env", ctx.env), root=kw.pop("root", root), **kw)
        with checks.judged("the language locks", "sdk-hash"):
            locks_section(checks, ctx)
        with checks.judged("the host measurement", "desktop-total"):
            # The output folder is where the final packages are kept: on the Mac it lies outside every measured
            # root, so each observation counts it; on hjw it is the run's own, under the controlled root.
            ctx.meter = ctx.lr.Meter(budget, ctx.cfg, tools.workspace, ctx.lock,
                                     own=(root, Path(ctx.env["TMPDIR"])), accounted=(output,))
            checks.check("every checkout of the three repositories this host holds, and this run's own checkout and "
                         "temporary folder, lies in a root the host's total measures; the run's output is in one, or "
                         "counted in each observation", bool(ctx.meter.coverage) and all(ctx.meter.coverage.values()),
                         "desktop-total", detail=ctx.meter.coverage, observed=ctx.meter.coverage)
        start = len(checks.rows)
        with checks.judged("the Python stage", "real-worker"):
            record, value = python_stage(ctx)
            ctx.stages["python"], ctx.python = record, value
            stage_checks(checks, ctx, "Python", record, value)
            python_checks(checks, ctx, value)
        ctx.whole["python"] = passed_since(checks, start)
        start = len(checks.rows)
        with checks.judged("the connector stage"):
            record, value = connector_stage(ctx, Path(ctx.python["connector_wheel"]))
            ctx.stages["python-connector"] = record
            stage_checks(checks, ctx, "connector", record, value)
            connector_checks(checks, ctx, value)
        ctx.whole["python-connector"] = passed_since(checks, start)
        with checks.judged("the backend package contents", "node-server"):
            server_packages(checks, ctx)
        with checks.judged("the fixtures", "escape"):
            record, ctx.fixtures = fixtures(checks, ctx)
            if record is not None:
                ctx.stages["fixtures"] = record
                stage_checks(checks, ctx, "fixtures", record, ctx.fixtures)
        with checks.judged("the server runtime allowlist", "node-server"):
            allowlist_section(checks, ctx)
        with checks.judged("the calibration", "soft-guidance"):
            calibration_section(checks, ctx)
        ctx.evidence["cache-root-audit.json"] = {
            "card": CARD, "controlled_env": {k: ctx.env.get(k) for k in ctx.policy["required_env"]},
            "stages": {name: {"audit": r["place"].get("audit"), "escapes": r["escapes"], "residue": r["residue"],
                              "cache_growth_bytes": r["place"].get("cache_growth_bytes")}
                       for name, r in ctx.stages.items()},
            "fixtures": (getattr(ctx, "fixtures", None) or {}).get("escape"), "known_residuals": list(RESIDUALS)}
    finally:
        env = os.environ
        places = sorted({(str(p), name) for name, p in [
            ("{output}", output), ("{output}", output.resolve()), ("{repo}", root), ("{repo}", root.resolve()),
            *(("{" + key + "}", Path(env[key])) for key in ("TMPDIR", "UV_CACHE_DIR", "npm_config_cache")
              if env.get(key)),
            *(("{workspace}", Path(p)) for p in [getattr(ctx, "workspace", None)] if p),
            ("{home}", Path.home())]}, key=lambda pair: -len(pair[0]))
        for name in EVIDENCE:
            write(output, name, ctx.evidence[name], places)
        write(output, "k16-stages.json", {"card": CARD, "slot": slot, "stages": ctx.stages}, places)
        token = env.get("YUKI_V4_LEASE")
        holding = sorted(p.relative_to(output).as_posix() for p in output.rglob("*")
                         if token and p.is_file() and token.encode() in p.read_bytes())
        checks.check("no file this run wrote, evidence or package, carries its K16 lease token", bool(token) and
                     holding == [], "escape", detail={"run_holds_a_lease": bool(token), "files_holding_it": holding})
        write(output, "assertions.json", checks.rows, places)
        write(output, "v4-delta-assertions.json", {
            clause: {"requirement": text, "checks": [r for r in checks.rows if r.get("k00") == clause]}
            for clause, text in K00.items()}, places)
    failed = checks.failures()
    if failed:
        raise AssertionError(f"{len(failed)} of {len(checks.rows)} checks failed: " + "; ".join(failed))
    return "language-path-receipt.json", {
        "status": "PASS", "card": CARD, "checks": len(checks.rows), "build_slot": slot,
        "k16": {name: {k: r.get(k) for k in ("pre_stage", "peak_observed", "sampler_peak_observed", "post_stage",
                                             "post_cleanup", "seconds")}
                for name, r in ctx.stages.items()},
        "k00": {clause: len([r for r in checks.rows if r.get("k00") == clause]) for clause in K00}}


def passed_since(checks, start):
    """Whether a section ran checks and every one passed."""
    return len(checks.rows) > start and all(row["passed"] for row in checks.rows[start:])


def tree_sha256(root, commit):
    """The tree digest yuki-core's ci/source.py gives a snapshot, the SHA-256 of {path: SHA-256 of its bytes} as sorted
    JSON, computed from the commit's own git objects: every file of its tree, read by git cat-file."""
    listed = subprocess.run(["git", "-C", str(root), "ls-tree", "-r", "-z", "--full-tree", commit],
                            capture_output=True, check=True).stdout
    blobs = []
    for entry in filter(None, listed.split(b"\0")):
        meta, _, path = entry.partition(b"\t")
        if meta.split()[1] == b"blob":
            blobs.append((path.decode(), meta.split()[2]))
    cat = subprocess.Popen(["git", "-C", str(root), "cat-file", "--batch"], stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def ask():  # apart from the reads, so neither pipe fills while the other waits
        cat.stdin.write(b"".join(oid + b"\n" for _, oid in blobs))
        cat.stdin.close()
    asking = threading.Thread(target=ask)
    asking.start()
    files = {}
    try:
        for path, oid in blobs:
            header = cat.stdout.readline().split()
            if len(header) != 3 or header[0] != oid:
                raise ValueError(f"git cannot read the blob of {path} at {commit}: {header}")
            digest, left = hashlib.sha256(), int(header[2])
            while left:
                chunk = cat.stdout.read(min(left, 1 << 20))
                if not chunk:
                    raise ValueError(f"git stopped inside the blob of {path} at {commit}")
                digest.update(chunk)
                left -= len(chunk)
            cat.stdout.read(1)
            files[path] = digest.hexdigest()
    finally:
        asking.join()
        cat.stdout.close()
        cat.wait()
    return sha(json.dumps(files, sort_keys=True).encode())


def source_commit(root):
    """This checkout's source identity, the commit and the tree digest that a git checkout and the snapshot made of it
    both prove: from git, where root is the top of its own git checkout, the commit, the tree digest of the commit's
    git objects, and whether the files differ from it; where git has none, as in a snapshot yuki-core's runner sent
    under runs/<id>, the snapshot's own .yuki-source.json once every file it names holds the SHA-256 it states and
    the tree digest matches, as ci/source.py checks it. Raises ValueError, saying why, when neither holds."""
    root = Path(root)
    top = subprocess.run(["git", "-C", str(root), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if top.returncode == 0 and Path(top.stdout.strip()).resolve() == root.resolve():
        commit = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "HEAD"], capture_output=True,
                                text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "--untracked-files=normal"],
                               capture_output=True, text=True, check=True).stdout.strip()
        return {"kind": "git", "commit": commit, "tree_sha256": tree_sha256(root, commit), "dirty": bool(dirty)}
    snapshot = root / ".yuki-source.json"
    if not snapshot.is_file():
        raise ValueError("no git and no .yuki-source.json: this checkout's source cannot be named")
    source = json.loads(snapshot.read_text(encoding="utf-8"))
    for name, expected in source["files"].items():
        path = root / name
        if not path.resolve().is_relative_to(root.resolve()):
            raise ValueError("source path escapes the snapshot: " + name)
        if not path.is_file() or sha(path.read_bytes()) != expected:
            raise ValueError("source hash mismatch: " + name)
    if sha(json.dumps(source["files"], sort_keys=True).encode()) != source["tree_sha256"]:
        raise ValueError("source tree digest mismatch")
    return {"kind": "verified snapshot", "commit": source.get("commit"), "tree_sha256": source["tree_sha256"],
            "dirty": source.get("dirty"), "snapshot_sha256": os.environ.get("YUKI_SOURCE_SNAPSHOT_SHA256")}


def source_identity(root):
    """source_commit(root), or what kept it from naming one: never a source left blank without a reason."""
    identity, error = attempt(lambda: source_commit(root))
    return identity or {"kind": "none", "why": error}
