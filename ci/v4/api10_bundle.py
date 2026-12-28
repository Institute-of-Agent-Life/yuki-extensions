"""Install only the pinned SDK, host modules and plugin packages, then run their consumers."""
import hashlib
import json
from pathlib import Path
import xml.etree.ElementTree as ET
import zipfile

import language_runner as lr

UNIT = "compat/plugin-api10"
LOCK = "239f5b2dd1017f8ce6cb395938b86c5771f83b97d6f685f4a50902b602f544b3"
ECHO = "examples/plugins/com.example.echo"
MONITOR = "plugins/subscription-monitor"


def materialize(unit, work, card):
    def read(name, sha):
        path = unit / name
        data = path.read_bytes()
        if path.is_symlink() or hashlib.sha256(data).hexdigest() != sha:
            raise RuntimeError("unreviewed plugin input: " + name)
        return data

    lock = json.loads(read("source.lock.json", LOCK))
    if lock["revision"] != "704dd0bb48d25cd2997aa7cb1deb61aa456221d8":
        raise ValueError("plugin baseline mismatch")
    requirements = work / "requirements.txt"
    requirements.write_bytes(read("requirements-linux-amd64.txt", lock["requirements"]))
    package = work / "api10.zip"
    consumer = work / "installed"
    with zipfile.ZipFile(package, "x") as target:
        for name, digest in lock["files"].items():
            target.writestr(zipfile.ZipInfo(name), read(name, digest))
        target.writestr(zipfile.ZipInfo("src/api10_consumer.py"), (unit / "api10_consumer.py").read_bytes())
        if card == "EXT-027":
            target.writestr(zipfile.ZipInfo("src/subscription_delivery.py"),
                            (unit / "subscription_delivery.py").read_bytes())
    with zipfile.ZipFile(package) as incoming:
        incoming.extractall(consumer)
    return dict(upstream=lock["revision"], lock=LOCK, package=lr.sha256(package)), requirements, consumer


def consume(root, output, card):
    if not __debug__:
        raise RuntimeError("acceptance needs assertions")
    place = lr.formal_place(card.lower(), root=root, scope=(UNIT,))
    try:
        place.require(("python", "uv"))
        report, reqs, consumer = materialize(root / UNIT, place.work, card)
        directory = place.work / "runtime"
        python = lr.env_python(directory)
        place.run(["uv", "venv", "--python", lr.interpreter(place.lock, place), directory], place.work)
        place.run(["uv", "pip", "install", "--python", python, "--only-binary", ":all:",
                   "--require-hashes", "-r", reqs], place.work)
        package = ECHO if card == "EXT-047" else MONITOR
        xml = place.work / "pytest.xml"
        # Isolated import of the packaged SDK and Host, with all plugin network attempts denied.
        bootstrap = (
            "import sys, pytest\n"
            "def offline(event, args):\n"
            "    if event in ('socket.connect', 'socket.getaddrinfo'): raise RuntimeError('network denied')\n"
            "sys.addaudithook(offline)\n"
            "sys.path.insert(0, sys.argv.pop(1))\n"
            "raise SystemExit(pytest.main(sys.argv[1:]))\n"
        )
        place.run([python, "-I", "-B", "-c", bootstrap, consumer / "src", "-q", "-p", "no:cacheprovider",
                   "-o", "asyncio_mode=auto", "--tb=short", "--junitxml", xml, package + "/tests"], consumer)
        nodes = list(ET.parse(xml).iter("testcase"))
        if not nodes or any(node.find("skipped") is not None for node in nodes):
            raise AssertionError("missing offline plugin tests")
        report["installed_tests"] = [node.attrib["name"] for node in nodes]
        path = "installed_api10.py" if card == "EXT-047" else "installed_monitor.py"
        run = place.run([python, "-I", "-B", root / "tests/peers" / path, consumer], place.work)
        report["consumer"] = json.loads(run["stdout"])
        result = "external-consumer-ledger.json" if card == "EXT-047" else "subscription-deliveries.json"
        (output / result).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    finally:
        place.reclaim()
    if place.escapes() or place.residue():
        raise RuntimeError("API 10 escaped the controlled workspace")
    return report
