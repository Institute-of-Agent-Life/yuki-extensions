"""Execute one task's acceptance scenarios and write named evidence."""

from __future__ import annotations

import argparse
import bz2
import gzip
import hashlib
import importlib.util
import json
import lzma
import os
import platform
import shutil
import stat
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import traceback
import uuid
import zipfile


def redact(text: str) -> str:
    """text with the K16 lease token this process holds written as its public run ID: the token is the build slot's
    credential, and on hjw it names the run's folder, so an output path carries it. ci/v4/case_kit.py names the run
    the same way."""
    token = os.environ.get("YUKI_V4_LEASE")
    return text.replace(token, "lease-" + hashlib.sha256(token.encode()).hexdigest()[:12]) if token else text


# How deep archives may nest, and how many bytes their members may unpack to, before one counts as unreadable here.
DEPTH, UNPACKED, CHUNK = 6, 4 << 30, 1 << 20
# Compressions nothing here unpacks, by their first bytes: zstd, 7z, rar, lz4, compress.
UNREAD = (b"\x28\xb5\x2f\xfd", b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07", b"\x04\x22\x4d\x18", b"\x1f\x9d")


def archive_kind(stream) -> str | None:
    """What archive stream holds, by its own bytes rather than its name: None when it is none this run knows."""
    stream.seek(0)
    head = stream.read(512)
    stream.seek(0)
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        return "zip"
    if head[:2] == b"\x1f\x8b":
        return "gzip"
    if head[:3] == b"BZh":
        return "bzip2"
    if head[:6] == b"\xfd7zXZ\x00":
        return "xz"
    if head[257:262] == b"ustar":
        return "tar"
    if head.startswith(UNREAD):
        return "unread"
    found = zipfile.is_zipfile(stream)  # a zip behind a prefix, as a self-extracting one
    stream.seek(0)
    return "zip" if found else None


def holds(stream, token: bytes) -> bool:
    """Whether token is anywhere in stream's bytes, read in chunks that overlap by less than the token."""
    stream.seek(0)
    tail = b""
    while chunk := stream.read(CHUNK):
        if token in tail + chunk:
            return True
        tail = (tail + chunk)[-(len(token) - 1):]
    return False


def members(kind, stream):
    """Each member of the archive in stream: its names, and its bytes as a stream, or None for no regular file."""
    stream.seek(0)
    if kind == "zip":
        with zipfile.ZipFile(stream) as pack:
            for info in pack.infolist():
                if info.flag_bits & 0x1:
                    raise ValueError(f"its member {info.filename} is encrypted")
                if info.is_dir():
                    yield [info.filename, info.comment.decode("utf-8", "replace")], None
                    continue
                with pack.open(info) as member:
                    yield [info.filename, info.comment.decode("utf-8", "replace")], member
            yield [pack.comment.decode("utf-8", "replace")], None
    elif kind == "tar":
        with tarfile.open(fileobj=stream, mode="r:") as pack:
            for info in pack:
                names = [info.name, info.linkname, info.uname, info.gname, *map(str, info.pax_headers.values())]
                yield names, pack.extractfile(info) if info.isreg() else None
    else:
        # A nested member can be a w+b spool. Never infer compression mode from it.
        opener = {"gzip": gzip.open, "bzip2": bz2.open, "xz": lzma.open}[kind]
        with opener(stream, "rb") as member:
            yield [], member


def spooled(member, left: list[int]):
    """A seekable copy of member's bytes, read through to their end, so that its checksum is checked; it counts
    against left, the bytes the archive may still unpack to."""
    copy = tempfile.SpooledTemporaryFile(max_size=16 << 20)
    while chunk := member.read(CHUNK):
        left[0] -= len(chunk)
        if left[0] < 0:
            copy.close()
            raise ValueError(f"it unpacks to more than {UNPACKED} bytes")
        copy.write(chunk)
    return copy


def scanned(stream, token: bytes, depth: int = 0, left: list[int] | None = None) -> str | None:
    """Why the archive in stream cannot be bundled: the token is in its bytes, or in a member's bytes or names at any
    depth, or it cannot be read through to its last member. None when it is clean."""
    left = [UNPACKED] if left is None else left
    kind = archive_kind(stream)
    if holds(stream, token):  # a tar's names, a zip's names and comments, a gzip's file name, a stored member
        return "it holds the token"
    if kind == "unread":
        return "it is in a compression nothing here unpacks"
    if kind is None:
        return None
    if depth >= DEPTH:
        return f"it nests archives deeper than {DEPTH}"
    try:
        for names, member in members(kind, stream):
            if any(token.decode() in name for name in names):
                return "a member's name holds the token"
            if member is None:
                continue
            with spooled(member, left) as copy:
                if why := scanned(copy, token, depth + 1, left):
                    return why if why.startswith("in a member") else f"in a member, {why}"
    except Exception as error:  # anything that keeps it from being read through to its end
        return f"it cannot be read through: {type(error).__name__}: {redact(str(error))}"
    return None


def replaced(path: str, data: bytes, mode: int) -> None:
    """path holding data, as a new file renamed over the old name, so that no other name of the old file changes."""
    fd, temp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".redacting-")
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
    os.chmod(temp, stat.S_IMODE(mode))
    os.replace(temp, path)


def relinked(path: str, target: str) -> None:
    """path as a new link to target, renamed over the old link."""
    temp = os.path.join(os.path.dirname(path), f".redacting-{uuid.uuid4().hex}")
    os.symlink(target, temp)
    os.replace(temp, path)


def withheld(out: Path) -> tuple[list[str], list[str]]:
    """The entries under out that held the lease token, each made to name the run's public ID instead, and those
    withheld whole, each removed. Every final name is settled first: a name holding the token takes its redacted
    name, or that with .N beside a name already taken. A file holding the token is replaced by a new file, never
    written through, so a name it shares outside out keeps its bytes; a link whose target holds the token is pointed,
    relative to its own new place, at its target's new name, and withheld when that target is not an entry of out;
    an archive is withheld when the token is in it at any depth or it cannot be read through. No raw file, archive,
    link or name holding the token stays in what is bundled from out. The changed entries' new paths, relative to
    out, and each withheld entry's path with why."""
    token = os.environ.get("YUKI_V4_LEASE")
    if not token:
        return [], []
    real = os.path.realpath(out)
    bases = {os.path.abspath(out), real}
    listing = {}  # each folder's entries, top-down, read before anything changes
    for folder, dirs, files in os.walk(real):
        relative = os.path.relpath(folder, real)
        listing[() if relative == "." else Path(relative).parts] = sorted(dirs + files)
    final = {(): ()}
    for folder, names in listing.items():  # a folder's final path is settled before its entries'
        taken = {name for name in names if token not in name}
        for name in names:
            new, n = name, 0
            if token in name:
                new = redact(name)
                while new in taken:
                    n += 1
                    new = f"{redact(name)}.{n}"
                taken.add(new)
            final[(*folder, name)] = (*final[folder], new)

    def at(parts):
        return os.path.join(real, *parts)
    changed, sealed, gone = set(), [], set()
    for parts in list(final)[1:]:
        path, mode = at(parts), os.lstat(at(parts)).st_mode
        if stat.S_ISLNK(mode) and token in (target := os.readlink(path)):
            where = os.path.normpath(os.path.join(os.path.dirname(path), target))
            base = next((b for b in bases if where == b or where.startswith(b + os.sep)), None)
            mapped = None if base is None else final.get(Path(os.path.relpath(where, base)).parts)
            if mapped is None:
                os.unlink(path)
                sealed.append((parts, "a link to a place that is not an entry of the evidence"))
                gone.add(parts)
                continue
            relinked(path, os.path.relpath(at(mapped), at(final[parts[:-1]])))
            changed.add(parts)
        elif stat.S_ISREG(mode):
            with open(path, "rb") as stream:
                why = scanned(stream, token.encode()) if (kind := archive_kind(stream)) else None
            if why:
                os.unlink(path)
                sealed.append((parts, why))
                gone.add(parts)
                continue
            if not kind and token.encode() in (data := Path(path).read_bytes()):
                replaced(path, data.replace(token.encode(), redact(token).encode()), mode)
                changed.add(parts)
    renamed = [parts for parts in final if parts and final[parts][-1] != parts[-1] and parts not in gone]
    for parts in sorted(renamed, key=len, reverse=True):  # deepest first: each one's folder still has its old name
        os.rename(at(parts), at((*parts[:-1], final[parts][-1])))
    return (sorted("/".join(final[parts]) for parts in changed | set(renamed)),
            sorted(f"{'/'.join(final[parts])} ({why})" for parts, why in sealed))


def witnessed(out: Path, report: dict) -> dict:
    """The manifest's part of a report's `witness`: {"assertions": names that passed, "nodes": {upstream node: the names
    that answer it}}. yuki-core's ci/upstream_nodes.py reads exactly this form, beside upstream-nodes.json."""
    proof = report.pop("witness", None)
    if proof is None:
        return {}
    names = proof["assertions"]
    if len(set(names)) != len(names):
        raise ValueError("an assertion was recorded twice")
    for node, by in proof["nodes"].items():
        if not by or not set(by) <= set(names):
            raise ValueError("no passed assertion answers " + node)
    raw = (redact(json.dumps(proof["nodes"], ensure_ascii=False, indent=2)) + "\n").encode()
    (out / "upstream-nodes.json").write_bytes(raw)
    return {"assertions": [{"name": name, "passed": True} for name in names],
            "artifacts": {"upstream-nodes.json": hashlib.sha256(raw).hexdigest()}}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--preparation", action="store_true", help="run independent preparation, not card acceptance")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    case = root / "tests" / "cases" / (args.task + ".py")
    if not case.is_file() or case.parent != root / "tests" / "cases":
        parser.error("unknown acceptance case")
    args.out.mkdir(parents=True, exist_ok=True)
    if (args.out / "manifest.json").exists():
        parser.error("evidence already exists; select a new output directory")
    spec = importlib.util.spec_from_file_location("acceptance_case", case)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    status = "PASS"
    report, proof = {}, {}
    try:
        runner = module.prepare if args.preparation else module.run
        report_name, report = runner(root, args.out.resolve())
        status = report.get("status", "PASS")
        if status == "PASS" and not args.preparation:
            proof = witnessed(args.out, report)
        report.pop("witness", None)
        (args.out / report_name).write_text(redact(json.dumps(report, ensure_ascii=False, indent=2)) + "\n",
                                            encoding="utf-8")
    except Exception:
        status = "FAIL"
        (args.out / "failure.txt").write_text(redact(traceback.format_exc()), encoding="utf-8")
        print(redact(traceback.format_exc()), end="", file=sys.stderr)
    leaked, sealed = withheld(args.out)
    if leaked or sealed:
        status = "FAIL"
        with (args.out / "failure.txt").open("a", encoding="utf-8") as failure:
            if leaked:
                failure.write("the K16 lease token was in evidence files, now rewritten with the run's public ID: "
                              + ", ".join(leaked) + "\n")
            if sealed:
                failure.write("evidence archives withheld whole, as the K16 lease token was in them or they could "
                              "not be read through: " + "; ".join(sealed) + "\n")
    snapshot = os.environ.get("YUKI_SOURCE_SNAPSHOT_SHA256")
    git = shutil.which("git") if not snapshot else None
    commit = subprocess.run([git, "rev-parse", "HEAD"], cwd=root, text=True, capture_output=True) if git else None
    # run_id tells this run apart from every other, whatever its folder is later called; host is the K16 host the
    # slot's holder (devrun, or yuki-core's runner) names the run for, beside the platform it ran on.
    manifest = {"task": args.task, "status": status, "run_id": uuid.uuid4().hex,
                "phase": "preparation" if args.preparation else "acceptance",
                "card_status": report.get("card_status", status),
                "host": os.environ.get("YUKI_V4_HOST"), "platform": platform.platform(), "python": sys.version,
                "source_commit": commit.stdout.strip() if commit and commit.returncode == 0 else None,
                "source_snapshot_sha256": snapshot, **(proof if status == "PASS" else {}),
                "command": [sys.executable, "ci/check.py", args.task, *(["--preparation"] if args.preparation else []), "--out", str(args.out)],
                "files": {p.relative_to(args.out).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                          for p in sorted(args.out.rglob("*")) if p.is_file()
                          and not any(part.startswith("._") for part in p.relative_to(args.out).parts)
                          and not {"work", "packages"}.intersection(p.relative_to(args.out).parts)}}
    (args.out / "manifest.json").write_text(redact(json.dumps(manifest, ensure_ascii=False, indent=2)) + "\n",
                                            encoding="utf-8")
    print(redact(json.dumps({"task": args.task, "status": status, "out": str(args.out)})))
    return 0 if status == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
