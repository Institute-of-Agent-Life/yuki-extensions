"""Export the pinned API pair inside the shared win Docker build slot."""

import argparse, hashlib, io, json, subprocess, sys, tarfile
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("core", "source", "desktop", "out"):
        parser.add_argument("--" + key, type=Path, required=True)
    args = parser.parse_args()
    if not __debug__:
        raise RuntimeError("input verification requires assertions")
    ext = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(args.core.resolve() / "ci"))
    import win_docker as w
    from v4.intake_main import BOOK, verify_book

    verify_book(BOOK)

    def sha(b):
        return hashlib.sha256(b).hexdigest()

    lock = json.loads((ext / "ci/v4/core-tools.lock.json").read_bytes())
    files = {}
    for p, h in lock["files"].items():
        data = subprocess.check_output(["git", "-C", args.core, "cat-file", "blob", lock["commit"] + ":" + p])
        assert sha(data) == h
        files["core/" + p] = data
    for p in ["ci/check.py", "tests/cases/EXT-078.py"]:
        files["ext/" + p] = (ext / p).read_bytes()
    for p in ["upstream-sources.json", "api-operations.json"]:
        files["input/" + p] = ((BOOK / "audit") / p).read_bytes()

    def git(repo, *args):
        return subprocess.run(["git", "-C", repo, *args], capture_output=True, check=True).stdout

    names = json.loads(files["input/upstream-sources.json"])["files"]
    paths = [p for p in names if p.startswith("src/") or p == "uv.lock"]
    blobs = io.BytesIO(
        subprocess.run(
            ["git", "-C", args.source, "cat-file", "--batch"],
            input="".join("704dd0bb48d25cd2997aa7cb1deb61aa456221d8:" + p + "\n" for p in paths).encode(),
            capture_output=True,
            check=True,
        ).stdout
    )
    for p in paths:
        oid, kind, size = blobs.readline().split()
        assert kind == b"blob" and oid.decode() == names[p] and ".." not in Path(p).parts
        files["input/" + p] = blobs.read(int(size))
        assert blobs.read(1) == b"\n"
    for p in "contracts/source.json contracts/client-api.openapi.json contracts/admin-api.openapi.json src/shared/contract.gen.ts src/shared/admin-contract.gen.ts build-tools/check-contract.mjs package-lock.json package.json".split():
        files["input/desktop/" + p] = git(
            args.desktop, "cat-file", "blob", "4157b0bb6064b39faffda2aa4323ae7b02a28c27:" + p
        )
    pkg = subprocess.check_output(
        [
            "curl",
            "-fsSL",
            "--max-time",
            "45",
            "https://codeload.github.com/Institute-of-Agent-Life/Yuki-Semantic-Participation/tar.gz/a6a13d4f04ecc36da26adb5f364abdb4f032fc1e",
        ]
    )
    assert sha(pkg) == "0e2cad3ad0f16e710e39f6fd2c9513c0a4c889ca54617ad6fdcb599f313a6ab4"
    with tarfile.open(fileobj=io.BytesIO(pkg)) as pack:
        for m in pack:
            if m.isfile() and "/src/yuki_participation/" in m.name:
                assert ".." not in Path(m.name).parts
                files["deps/yuki_participation/" + m.name.split("/src/yuki_participation/")[1]] = (
                    pack.extractfile(m).read()
                )
    files["guard.py"] = (ext / "ci/v4/openapi_guest.py").read_bytes()
    files["input.json"] = json.dumps(
        dict(core=lock["commit"], files={n: sha(d) for n, d in files.items()}), sort_keys=True
    ).encode()
    command = (
        'set -eu\nmkdir -p /tmp/yuki/work /tmp/yuki/home /tmp/yuki/out\ncd /tmp/yuki/work\npython3 -c "import tarfile,sys; tarfile.open(fileobj=sys.stdin.buffer,mode=\x27r|xz\x27).extractall(filter=\x27data\x27)"\npython3 -B guard.py '
        + sha(files["input.json"])
    )
    with w.Journal(w.HISTORY) as history, io.BytesIO() as buf:
        with tarfile.open(mode="w:xz", fileobj=buf, preset=6) as tf:
            for n, b in files.items():
                info = tarfile.TarInfo(n)
                info.size = len(b)
                info.mtime = 946684800
                tf.addfile(info, io.BytesIO(b))
        print("Sending", buf.tell())
        image = w.build_image((w.ROOT / w.RECIPE).read_bytes())
        sys.exit(
            w.run(image, args.out.resolve(), buf, history, command=command, stage_name="EXT-078:workspace")
        )


if __name__ == "__main__":
    main()
