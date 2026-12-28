"""Installed Connector against the pinned screen recorder plus original Manager receipts."""
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ci/v4"))
import environment_consumer
import language_runner as lr
import release_inputs
from case_kit import write
from wire_consumer import UNIT, original

FIXTURES = {
    "test_computer_use_e2e.py": "fc17eb9d2fad8acf7858dcb27cf54dee9d57cc7141ecdd5bf066e4bb0a2bc56b",
    "test_desk_e2e.py": "02f81f40cf1c61d3d3f81b52f48144a436802556dcb83ee737a625cd3805a868",
    "desk_support.py": "b7831f2170b78110a587c8a63135dd752f1b8c439b5cb93e151b12c1a32b2dce",
    "test_desktop_stdio_lifecycle.py": "811849332cb7eb86b07280b22c787467986aea6d31096086e776f53e71eb7965",
    "fakes/screen_connector.py": "af93bd97a6c0e40afa18d95d95f7b17b06258c2161e913f48056e80a064d9fa5",
}


def run(root, output):
    actions = "tests/unit/test_computer_actions.py"
    original(root / environment_consumer.UNIT / actions,
             "54c541de3f62b4d19ca4e9858d5798a3438ba77d1b534ee0713d177ad65cf76d")
    _, report = environment_consumer.exercise(
        root, "EXT-076", "manager.json", [actions], [actions],
        ["native macOS and Windows input", "live CDP and display hotplug"])
    place = lr.formal_place("desktop-connector", root=root, scope=(UNIT,))
    try:
        unit = root / UNIT
        wheel = lr.python_wheel(unit, place.work / "dist", place, place.lock)["wheel"]
        pin = release_inputs.verify(unit, wheel)
        python = lr.install_env(unit, place.work / "runtime", place, place.lock, offline=False)
        place.run(["uv", "pip", "install", "--python", python, "--no-deps", "--no-index", wheel], unit)
        dev = place.work / "dev.txt"
        place.run(["uv", "export", "--frozen", "--only-group", "dev", "--python", python, "-o", dev], unit)
        place.run(["uv", "pip", "install", "--python", python, "--require-hashes", "-r", dev], unit)
        suite = place.work / UNIT / "tests"
        for name, expected in FIXTURES.items():
            path = suite / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(original(root / "compat/desktop5" / name, expected))
        xml = place.work / "desktop.xml"
        place.run([python, "-I", "-B", "-c",
                   "import os,pytest,sys;sys.path.insert(0,os.getcwd());raise SystemExit(pytest.main(sys.argv[1:]))",
                   "-q", "--tb=short", "-o", "asyncio_mode=auto", "-p", "no:cacheprovider",
                   "--junitxml", xml, "test_computer_use_e2e.py", "test_desk_e2e.py"], suite, timeout=240)
        nodes = list(ET.parse(xml).iter("testcase"))
        if len(nodes) < 9 or any(node.find("skipped") is not None for node in nodes):
            raise RuntimeError("incomplete screen suite")
        report.update(connector=pin, wheel=lr.sha256(wheel), connector_tests=[n.get("name") for n in nodes],
                      driver="fixture screen, installed Connector, loopback websocket")
        for name, selector in [("background-window-negative-matrix", "window"),
                               ("display-removal", "display")]:
            cases = [test for test in report["connector_tests"] if selector in test]
            if not cases:
                raise ValueError("no " + selector + " scenarios")
            write(output, name + ".json", dict(driver=report["driver"], tests=cases), [])
    finally:
        place.reclaim()
    if place.escapes() or place.residue() or place.left_running:
        raise RuntimeError("desktop fixture left resources")
    return "computer-browser-capabilities.json", report
