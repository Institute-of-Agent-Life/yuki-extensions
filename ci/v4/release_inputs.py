"""Verify offline handbook and Connector release assets against the reviewed main inputs."""
import hashlib
import json
import zipfile

PINS = {'handbook': 'cfaf8371d0c321d4271f15af93cfa48c9e8f6c9ec9c1906901b8292663644a44', 'yuki-agent-connector': '154792af20993f9053d9bd3c6b5f1672173f398b95f9ba886d38208282bb744d'}
REVISION = "704dd0bb48d25cd2997aa7cb1deb61aa456221d8"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def verify(unit, wheel):
    raw = (unit / "source.lock.json").read_bytes()
    lock = json.loads(raw)
    if digest(raw) != PINS[unit.name] or lock["commit"] != REVISION:
        raise ValueError("unreviewed release source " + unit.name)
    files = lock["files"]
    for name, expected in files.items():
        path = unit / name
        if path.is_symlink() or digest(path.read_bytes()) != expected:
            raise ValueError("changed release input " + name)
    expected = {name[4:]: sha for name, sha in files.items() if name.startswith("src/")}
    with zipfile.ZipFile(wheel) as archive:
        paths = [p for p in archive.namelist() if not p.endswith("/") and ".dist-info/" not in p]
        if sorted(paths) != sorted(expected) or any(digest(archive.read(p)) != sha for p, sha in expected.items()):
            raise ValueError("wheel does not match locked " + unit.name +
                             ": " + str(sorted(set(paths) ^ set(expected))[:4]))
    return dict(revision=REVISION, members=len(expected), lock=digest(raw))


def rejection_cases(checks, unit, wheel, directory):
    with zipfile.ZipFile(wheel) as original:
        victims = ["yuki/handbook/pages/web-search.md", "yuki/handbook/CHANGELOG.md"] if unit.name == "handbook" else [
            "yuki_agent_connector/__init__.py", "yuki_agent_connector/drivers/acp.py"]
        for name in victims:
            trial = directory / (unit.name + ".whl")
            with zipfile.ZipFile(trial, "w") as bad:
                for path in original.namelist():
                    if name != path:
                        bad.writestr(path, original.read(path))
                    elif path.endswith("__init__.py"):
                        bad.writestr(path, b'__version__ = "0.4.4.dev1"')
            try:
                verify(unit, trial)
            except ValueError as error:
                checks.check("reject altered or missing " + name, "wheel does not match" in str(error))
            else:
                checks.check("reject altered or missing " + name, False)
