"""Run personal HTTP consumers in a fresh, locked Linux Python environment."""

import hashlib
import json
import shutil
import xml.etree.ElementTree as ET

import language_runner as lr

UNIT = "plugins/client/python"


def exercise(root, output, card, suite, report_name, extra=None):
    place = lr.formal_place(card.lower(), root=root, scope=(UNIT,))
    try:
        place.require(("python", "uv"))
        runtime = place.work / "runtime"
        python = lr.env_python(runtime)
        place.run(["uv", "venv", "--python", lr.interpreter(place.lock, place), runtime], place.work)
        locked = root / UNIT / "requirements-linux-amd64.txt"
        place.run(["uv", "pip", "install", "--python", python, "--require-hashes",
                   "--only-binary", ":all:", "-r", locked], place.work)
        location = place.work / "installed"
        shutil.copytree(root / UNIT / "yuki", location / "yuki")
        test = location / suite
        shutil.copyfile(root / UNIT / "tests" / suite, test)
        xml = place.work / "tests.xml"
        bootstrap = (
            "import sys, pytest\n"
            "def local(event, args):\n"
            "    if event == 'socket.connect' and args[1][0] != '127.0.0.1': raise RuntimeError('loopback only')\n"
            "sys.addaudithook(local)\n"
            "sys.path.insert(0, sys.argv.pop(1))\n"
            "raise SystemExit(pytest.main(sys.argv[1:]))\n"
        )
        place.run([python, "-I", "-B", "-c", bootstrap, location, "-q", "-p", "no:cacheprovider",
                   "--tb=short", "--junitxml", xml, "-o", "asyncio_mode=auto", test], location)
        cases = list(ET.parse(xml).iter("testcase"))
        if not cases or any(c.find("skipped") is not None for c in cases):
            raise AssertionError("incomplete client suite")
        report = {"card": card, "fixture": "offline HTTP contract; no live model", "api_revision": 21,
                  "lock": hashlib.sha256(locked.read_bytes()).hexdigest(),
                  "tests": [case.attrib["name"] for case in cases], "pending": ["Rust Host integration"]}
        if extra:
            (output / extra).write_text(json.dumps(report, indent=2))
    finally:
        place.reclaim()
    if place.escapes() or place.residue() or place.left_running:
        raise RuntimeError("personal client left resources")
    return report_name, report
