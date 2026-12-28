"""Exercise the installed connector and its actual old wire peers in the project slot."""
import json
from pathlib import Path
import shutil
import sys
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / name) for name in ("ci/v4", "plugins/local-agent/python")]
from case_kit import held_slot, write
import connector_source
import language_runner as lr
import release_inputs
from yuki_local_agent.wire import Catalog, without_file_copies

UNIT = "packages/yuki-agent-connector"
VERSION = "0.10.14"


def pinned(file, sha):
    data = file.read_bytes()
    if file.is_symlink() or release_inputs.digest(data) != sha:
        raise ValueError("unreviewed connector file " + file.name)
    return json.loads(data)


def sources(unit, inputs, pins):
    current = {p.relative_to(unit).as_posix(): lr.sha256(p) for p in (unit / "src").rglob("*") if p.is_file()}
    versions = {}
    for version, pin in pins.items():
        previous = current if version == VERSION else {
            name: lr.sha256(inputs / version / name) for name in pin["objects"]}
        changed = sorted(name for name in current.keys() | previous.keys() if previous.get(name) != current.get(name))
        versions[version] = dict(commit=pin["commit"], changed_since=changed, files=len(previous))
    return versions


def wire(root, inputs, python, place):
    results = {}
    for version in ("0.10.12", "0.10.13", VERSION):
        state = place.work / ("state-" + version)
        state.mkdir()
        source = "" if version == VERSION else inputs / version / "src"
        argv = [python, "-I", "-B", root / "tests/peers/installed_connector.py", state, version, source]
        frame = json.loads(place.run(argv, place.work)["stdout"])
        catalog = Catalog.parse("fixture-device", frame, hello=True)
        assert catalog.receive_files and not catalog.full_access
        assert catalog.fetch_files == (version != "0.10.12")
        assert catalog.device_version == (version if version == VERSION else None)
        results[version] = dict(protocol=frame["protocol_version"], receive=catalog.receive_files,
                                fetch=catalog.fetch_files, reported_version=catalog.device_version)

    for update in (dict(protocol_version=4), dict(protocol_version=6), dict(protocol_version=5.0),
                   dict(device_id="other"), dict(instances=[{"id": "duplicate"}] * 2)):
        try:
            Catalog.parse("fixture-device", {**frame, **update}, hello=True)
        except ValueError:
            continue
        raise AssertionError("invalid handshake accepted")
    for caps in ({}, {"version": VERSION, "fetch_files": 1, "receive_files": "true", "full_access": "false"}):
        snapshot = Catalog.parse("fixture-device", dict(type="catalog", instances=[], device_capabilities=caps),
                                 hello=False)
        assert not (snapshot.receive_files or snapshot.fetch_files or snapshot.full_access)

    diff = dict(type="diff", path="notes", oldText="before", newText="after")
    other = dict(type="text", newText="kept")
    native = dict(time=1234, content=[diff, other])
    event = dict(payload=dict(native=native))
    assert without_file_copies(event) == event
    native["rawInput"] = {}
    assert without_file_copies(event) == event
    native["rawInput"] = dict(text="original")
    receipt = without_file_copies(event)["payload"]["native"]
    assert receipt == {**native, "content": [dict(type="diff", path="notes"), other]}
    assert event["payload"]["native"]["content"][0]["newText"] == "after"
    return dict(hello=results, rejected_handshakes=5, capability_downgrade=True, diff_projection=True)


def offline(root, unit, inputs, python, place, output, pins):
    cases = pinned(root / "ci/v4/connector-cases.json",
                   "3a91947f1b975297771f15f18e2a69485c55dc0277352df15f0cc04da4d7b98a")
    suite = place.work / "suite" / UNIT
    for name in pins[VERSION]["objects"]:
        dest = suite / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(inputs / VERSION / name, dest)
    requirements = place.work / "dev.txt"
    place.run(["uv", "export", "--frozen", "--only-group", "dev", "--python", python,
               "--output-file", requirements], unit)
    place.run(["uv", "pip", "install", "--python", python, "--require-hashes", "-r", requirements], unit)
    xml = place.work / "pytest.xml"
    omit = [f"--deselect=tests/{Path(row['file']).name}::{row['test']}" for row in cases.values() if row["native"]]
    done = place.run([python, "-I", "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=short",
                      "--disable-warnings", "--junitxml", xml, "-o", "asyncio_mode=auto",
                      "tests", *omit], suite, check=False)
    outcomes = {}
    failed = []
    for node in ET.parse(xml).iter("testcase"):
        file = node.get("classname", "").split(".")
        name = node.get("name", "").split("[")[0]
        module = next((part for part in file if part.startswith("test_")), "")
        states = outcomes.setdefault((module, name), [])
        if node.find("error") is not None or node.find("failure") is not None:
            failed.append(module + "::" + name)
            states.append("failed")
        else:
            states.append("skipped" if node.find("skipped") is not None else "passed")
    missing = []
    for key, row in cases.items():
        states = outcomes.get((Path(row["file"]).stem, row["test"]), [])
        if row["native"]:
            assert not states
            row["status"] = "pending-native"
        elif not row["file"].startswith(UNIT + "/tests/"):
            row["status"] = "pending-host"
        elif not states:
            missing.append(key)
            row["status"] = "missing"
        else:
            row["status"] = "failed" if "failed" in states else "skipped" if "skipped" in states else "passed"
            row["nodes"] = states
    write(output, "native-driver-parity.json", dict(scope="installed wheel, fixture drivers and loopback only",
                                                     cases=cases), [])
    acp = {k: v for k, v in cases.items() if Path(v["file"]).name.startswith("test_acp_")}
    write(output, "acp-discovery-handshake.json", acp, [])
    if done["exit_code"] or failed or missing or not acp:
        raise RuntimeError(f"Connector pytest exit {done['exit_code']}, failed {failed}, missing {missing}")
    return {s: sum(row["status"] == s for row in cases.values()) for s in sorted({v["status"] for v in cases.values()})}


def run(root, output):
    if not __debug__:
        raise RuntimeError("acceptance requires assertions")
    slot = held_slot(root, "EXT-075")
    unit = root / UNIT
    inputs = root / ".connector-input"
    pins = pinned(connector_source.LOCK, "00d07078b5384c27dff4e730ac881d5351c2aed82536c9bd5b42a04f628fdfec")
    connector_source.verify(inputs)
    scripts = pinned(unit / "scripts.lock.json", "4e35f4b79305a14770e7dd127e4719f7ac6ee59ea297fe7792ca8121bfc6afa7")
    assert scripts["commit"] == pins[VERSION]["commit"] == release_inputs.REVISION
    for name, digest in scripts["files"].items():
        assert not (unit / name).is_symlink() and lr.sha256(unit / name) == digest
    place = lr.formal_place("connector-5", root=root, scope=(UNIT,))
    try:
        wheel = lr.python_wheel(unit, place.work / "dist", place, place.lock)["wheel"]
        checked = release_inputs.verify(unit, wheel)
        checked.update(wheel=wheel.name, sha256=lr.sha256(wheel), uv_lock=lr.sha256(unit / "uv.lock"))
        write(output, "wheel-lock.json", checked, [])
        write(output, "connector-01014-source-diff.json", sources(unit, inputs, pins), [])
        write(output, "desktop-connector-producer-manifest.json",
              dict(version=VERSION, protocol=5, package=UNIT, scripts=scripts, source=checked,
                   pyproject=lr.sha256(unit / "pyproject.toml"), runtime="pending DESK-003"), [])
        python = lr.install_env(unit, place.work / "runtime", place, place.lock, offline=False)
        place.run(["uv", "pip", "install", "--python", python, "--no-deps", "--no-index", wheel], unit)
        result = place.run([python, "-I", "-B", "-m", "yuki_agent_connector", "--version"], place.work)
        assert VERSION in result["stdout"] + result["stderr"]
        write(output, "connector-wire5-compat.json", wire(root, inputs, python, place), [])
        totals = offline(root, unit, inputs, python, place, output, pins)
    finally:
        place.reclaim()
    if place.escapes():
        raise RuntimeError("Connector checks escaped the controlled workspace")
    return "connector-install.json", dict(slot=slot, version=VERSION, definitions=totals, live_agents=False)
