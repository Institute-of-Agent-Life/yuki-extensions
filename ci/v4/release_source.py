"""Intake for EXT-082. Send only the reviewed public deployment files, never a live checkout."""
from hashlib import sha1
import io
from pathlib import Path
import subprocess

COMMIT = "704dd0bb48d25cd2997aa7cb1deb61aa456221d8"
TREE = "cfd885d8090e44e93e2259140a476cd4a7f79fd9"
VERSION = "4.2.1"
LOCK = Path(__file__).with_name("release-source.lock.json")


def snapshot(repo):
    import json

    def git(*args):
        return subprocess.run(["git", "-C", repo, *args], capture_output=True, check=True).stdout

    if git("rev-parse", COMMIT + "^{tree}").decode().strip() != TREE:
        raise ValueError("unreviewed release tree")
    pins = json.loads(LOCK.read_bytes())
    batch = "".join(COMMIT + ":" + name + "\n" for name in pins)
    blobs = io.BytesIO(subprocess.run(["git", "-C", repo, "cat-file", "--batch"], input=batch.encode(),
                                      capture_output=True, check=True).stdout)
    files = {}
    for name, expected in pins.items():
        sha, kind, size = blobs.readline().split()
        if kind != b"blob" or sha.decode() != expected or Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError("unexpected release file " + name)
        files[name] = blobs.read(int(size))
        if blobs.read(1) != b"\n":
            raise ValueError("truncated release file " + name)
    verify(files)
    return files


def verify(files):
    import json

    lock = json.loads(LOCK.read_bytes())
    if set(files) != set(lock):
        raise ValueError("release source inventory mismatch")
    for name, data in files.items():
        if sha1(b"blob %d\0" % len(data) + data).hexdigest() != lock[name]:
            raise ValueError("modified release source " + name)
