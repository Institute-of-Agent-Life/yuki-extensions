"""Run the protocol/continuity peers against a hash-checked installed Connector, outside its sources."""
import ast
from pathlib import Path
import shutil
import xml.etree.ElementTree as ET

from case_kit import held_slot, write
import language_runner as lr
import release_inputs

UNIT = "packages/yuki-agent-connector"
LOCAL = "plugins/local-agent/python"
TRANSPORT = "59bbc58921cf5c7135215d6b127fc9fd2664c6d723042daf8551a87e65baec3b"
WIRE_TEST = "b222efcba207b7f6b087ec541ba11d3c0eaac2747be2e6ea4eeb460e8891b8d5"
ADDRESS_TEST = "50fe9c60e0b6c230e393d592a140a1818ff9ac7503859dc4881d816279fceb03"


def original(path, expected):
    if lr.sha256(path) != expected:
        raise ValueError("changed protocol source")
    return path.read_text()


def address_cases(source):
    """Keep the four stand-alone CLI tests intact, omit Bot fixtures and the full sandbox case."""
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)
    for node in tree.body:
        skip = (isinstance(node, ast.ImportFrom) and node.module.startswith(("tests.", "yuki."))) or (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in
            {"address_evidence", "test_running_connector_keeps_original_shell_when_address_is_saved"})
        if skip:
            start = min(x.lineno for x in [node, *getattr(node, "decorator_list", [])])
            for idx in range(start - 1, node.end_lineno):
                lines[idx] = "\n"
    return "".join(lines) + "\n@pytest.fixture\ndef address_evidence():\n    return {}\n"


def verify(root, output, card, *, additional=None):
    slot = held_slot(root, card)
    unit = root / UNIT
    place = lr.formal_place(card.lower(), root=root, scope=(UNIT, LOCAL))
    try:
        work = place.work
        wheel = lr.python_wheel(unit, work / "dist", place, place.lock)["wheel"]
        pin = release_inputs.verify(unit, wheel)
        python = lr.install_env(unit, work / "runtime", place, place.lock, offline=False)
        place.run(["uv", "pip", "install", "--python", python, "--no-deps", "--no-index", wheel], unit)
        dev = work / "dev.txt"
        place.run(["uv", "export", "--frozen", "--only-group", "dev", "--python", python, "-o", dev], unit)
        place.run(["uv", "pip", "install", "--python", python, "--require-hashes", "-r", dev], unit)
        source = root / "compat/wire5"
        suite = work / "suite"
        suite.mkdir()
        if card == "EXT-011":
            original(root / LOCAL / "yuki/external_agents/transport.py", TRANSPORT)
            case = original(source / "test_external_agent_transport.py.txt", WIRE_TEST)
            (suite / "test_upstream.py").write_text(case)
            peer = "devices"
        elif card == "EXT-014":
            peer = "computer"
            for name, expected in additional.items():
                (suite / name).write_text(original(source / (name + ".txt"), expected))
        else:
            case = address_cases(original(source / "test_connector_address_e2e.py.txt", ADDRESS_TEST))
            (suite / "test_upstream.py").write_text(case)
            peer = "address"
        shutil.copyfile(root / f"tests/peers/installed_{peer}.py", suite / "test_installed.py")
        report = work / "results.xml"
        place.run([python, "-I", "-B", "-c",
                   "import sys,pytest;sys.path.insert(0,sys.argv.pop(1));raise SystemExit(pytest.main(sys.argv[1:]))",
                   root / LOCAL, "-q", "--tb=short", "-o", "asyncio_mode=auto", "-p", "no:cacheprovider",
                   "--junitxml", report, "."], suite, timeout=180)
        nodes = list(ET.parse(report).iter("testcase"))
        minimum = {"EXT-011": 7, "EXT-014": 15, "EXT-070": 11}[card]
        if len(nodes) < minimum or any(node.find("skipped") is not None for node in nodes):
            raise RuntimeError("incomplete wire suite")
        names = [node.get("name") for node in nodes]
        info = dict(slot=slot, source=pin, sha256=lr.sha256(wheel), tests=names, protocol=5,
                    authority="fixture", transport="loopback websocket, no public ingress")
    finally:
        place.reclaim()
    if place.escapes():
        raise RuntimeError("wire tests escaped controlled workspace")
    if card == "EXT-011":
        write(output, "agent-grants.json", dict(suite=names, scope="one fixture actor; revoked before dispatch"), [])
        write(output, "protocol-range.json", dict(min_connector_protocol=5, connector_protocol=5,
                                                   refused=[4, 6, None, 5.0, "5"]), [])
        return "device-catalog.json", info
    if card == "EXT-014":
        info.update(transport="installed connector, temporary files and local fixtures",
                    pending=["Host and Manager cross-repository scenarios"])
        return "computer-byte-cursors.json", info
    info["pending"] = ["T0561 live Bot sandbox terminal"]
    return "connector-address-continuity.json", info
