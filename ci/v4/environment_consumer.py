"""Exercise the reviewed Manager and the extension in one isolated Linux slot."""
import hashlib
import json
import zipfile
import xml.etree.ElementTree as ET

import language_runner as lr

UNIT = "plugins/env/python"
# The Host bridge, its declaration for the image and its tests; the first two are what an installation runs.
BRIDGE = ("src/yuki/sandbox/host_bridge.py", "deploy/yuki-plugins.toml", "tests/test_host_bridge.py")
SDK = "compat/stable-1.4/yuki_plugin_sdk-1.4.0-py3-none-any.whl"
SDK_SHA256 = "508e1b6189c10257a43b5db6541ff22d23a7f9676e3ef0eb75b0c99f76ec83ba"
# The sticker plugin beside it, and what its tests read pictures with.
STICKERS = ("src/yuki/emoji/library.py", "src/yuki/emoji/models.py", "src/yuki/emoji/host_bridge.py",
            "tests/test_sticker_bridge.py")
PICTURES = "plugins/media/inspection-requirements.txt"
LOCK = "46c3788b8f8cc2e179262f64521383995959b4a50d0ddc4553ecaee0e7853fbf"


def witness(cases, answers, also):
    """The run's passed tests, and those of `answers` (files copied from upstream) as the upstream nodes they are.
    `also` is {upstream node: the test here that answers it in another form}."""
    names = [case.attrib["classname"].replace(".", "/") + ".py::" + case.attrib["name"] for case in cases]
    nodes = {name: [name] for name in names
             if (file := name.split("::")[0]) in answers and name.split("[")[0] not in answers[file]}
    if {name.split("::")[0] for name in nodes} != set(answers):
        raise AssertionError("a copied upstream file ran no test")
    if not set(also.values()) <= set(names) or not nodes.keys().isdisjoint(also):
        raise AssertionError("a test that answers an upstream one did not run, or both did")
    nodes.update((node, [name]) for node, name in also.items())
    return {"assertions": names, "nodes": nodes}


def exercise(root, card, name, tests, extra, pending, sdk=False, pictures=False, answers=None, also=None):
    """`answers` is {copied upstream test file: its tests whose body differs here}; it adds the report's witness."""
    source = root / UNIT
    raw = (source / "source.lock.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != LOCK:
        raise ValueError("unreviewed environment source")
    lock = json.loads(raw)
    place = lr.formal_place(card.lower(), root=root, scope=(UNIT,))
    try:
        place.require(("python", "uv"))
        runtime = place.work / "runtime"
        python = lr.env_python(runtime)
        place.run(["uv", "venv", "--python", lr.interpreter(place.lock, place), runtime], place.work)
        deps = root / "plugins/client/python/requirements-linux-amd64.txt"
        for listed in (deps, root / PICTURES) if pictures else (deps,):
            place.run(["uv", "pip", "install", "--python", python, "--require-hashes",
                       "--only-binary", ":all:", "-r", listed], place.work)
        location = place.work / "environment"
        for path in [*lock["files"], *extra]:
            data = (source / path).read_bytes()
            if path in lock["files"] and hashlib.sha256(data).hexdigest() != lock["files"][path]:
                raise ValueError("source drift: " + path)
            target = location / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        if sdk:
            wheel = root / SDK
            if hashlib.sha256(wheel.read_bytes()).hexdigest() != SDK_SHA256:
                raise ValueError("unreviewed plugin SDK")
            with zipfile.ZipFile(wheel) as packed:
                packed.extractall(location / "src")
        xml = place.work / "manager.xml"
        # Child supervisors and process-restart tests import exactly the same staged modules.
        bootstrap = """
import os, pytest, sys, tempfile
from pathlib import Path
from types import SimpleNamespace

class SocketPaths:
    @pytest.fixture(autouse=True)
    def socket_paths(self, request, monkeypatch):
        # Only the reviewed test modules' two tempfile entry points request /tmp explicitly.
        # Keep AF_UNIX sockets short and inside the leased volume, including after a failed test.
        if request.path.name not in {"test_computer_control.py", "test_computer_lifecycle.py"}:
            yield
            return
        controlled = Path("/tmp/yuki/tmp")
        if Path(os.environ["TMPDIR"]).resolve() != controlled or controlled.resolve() != controlled:
            raise RuntimeError("unexpected socket scratch root")
        with tempfile.TemporaryDirectory(prefix="sock-", dir=controlled) as scratch:
            def redirect(factory):
                def create(*args, **kwargs):
                    if kwargs.get("dir") == "/tmp":
                        kwargs["dir"] = scratch
                    return factory(*args, **kwargs)
                return create
            monkeypatch.setattr(request.module, "tempfile", SimpleNamespace(
                mkdtemp=redirect(tempfile.mkdtemp), TemporaryDirectory=redirect(tempfile.TemporaryDirectory)))
            yield

paths = [os.getcwd(), os.path.abspath("src")]
os.environ.update(PYTHONPATH=os.pathsep.join(paths), PYTHONDONTWRITEBYTECODE="1")
sys.path[:0] = paths
raise SystemExit(pytest.main(sys.argv[1:], plugins=[SocketPaths()]))
"""
        place.run([python, "-I", "-B", "-c", bootstrap, "-q", "-p", "no:cacheprovider",
                   "--tb=short", "--junitxml", xml, "-o", "asyncio_mode=auto", *tests], location)
        cases = list(ET.parse(xml).iter("testcase"))
        if not cases or any(list(case.iter("skipped")) for case in cases):
            raise AssertionError("environment checks skipped")
        report = {"card": card, "commit": lock["commit"], "source_lock_sha256": LOCK,
                  "dependencies_sha256": hashlib.sha256(deps.read_bytes()).hexdigest(),
                  "scope": "Linux isolated Manager store and local fixture inputs",
                  "tests": [case.attrib["name"] for case in cases], "pending": pending}
        if answers:
            report["witness"] = witness(cases, answers, also or {})
    finally:
        place.reclaim()
    if place.escapes() or place.residue() or place.left_running:
        raise RuntimeError("environment test left resources")
    return name, report
