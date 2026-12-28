"""Carry only reviewed main tests and the two historical, unmodified protocol-5 libraries."""
import hashlib
import io
import json
from pathlib import Path
import subprocess

LOCK = Path(__file__).with_name("connector-inputs.lock.json")
BASE = "packages/yuki-agent-connector/"


def verify(folder):
    for key, pin in json.loads(LOCK.read_bytes()).items():
        for name, oid in pin["objects"].items():
            path = folder / key / name
            data = path.read_bytes()
            if path.is_symlink() or hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() != oid:
                raise ValueError("changed Connector input " + name)


def snapshot(repo):
    inputs = {}
    for key, pin in json.loads(LOCK.read_bytes()).items():
        names = pin["objects"]
        paths = "".join(pin["commit"] + ":" + BASE + name + "\n" for name in names)
        blobs = io.BytesIO(subprocess.run(["git", "-C", repo, "cat-file", "--batch"], input=paths.encode(),
                                          check=True, capture_output=True).stdout)
        for name, oid in names.items():
            actual, kind, size = blobs.readline().split()
            if kind != b"blob" or oid != actual.decode() or Path(name).is_absolute() or ".." in Path(name).parts:
                raise ValueError("invalid Connector source " + name)
            inputs[key + "/" + name] = blobs.read(int(size))
            if blobs.read(1) != b"\n":
                raise ValueError("truncated Git blob")
    return inputs
