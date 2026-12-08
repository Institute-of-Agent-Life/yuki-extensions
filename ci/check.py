"""Execute one task's acceptance scenarios and write named evidence."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import platform
import shutil
from pathlib import Path
import subprocess
import sys
import traceback
import uuid


def redact(text: str) -> str:
    """text with the K16 lease token this process holds written as its public run ID: the token is the build slot's
    credential, and on hjw it names the run's folder, so an output path carries it. ci/v4/case_kit.py names the run
    the same way."""
    token = os.environ.get("YUKI_V4_LEASE")
    return text.replace(token, "lease-" + hashlib.sha256(token.encode()).hexdigest()[:12]) if token else text


def withheld(out: Path) -> list[str]:
    """The entries under out that held the lease token, each made to name the run's public ID instead: a file's
    bytes rewritten in place, a link pointed at its redacted target, and a name renamed beside whatever already has
    the redacted name. No raw file, link or name holding the token stays in what is bundled from out. Their paths
    now, relative to out."""
    token = os.environ.get("YUKI_V4_LEASE")
    if not token:
        return []
    found, names = [], {}
    for folder, dirs, files in os.walk(out, topdown=False):
        for name in files + dirs:
            path = Path(folder) / name
            if path.is_symlink():
                if token in (target := os.readlink(path)):
                    path.unlink()
                    path.symlink_to(redact(target))
                    found.append(path)
            elif name in files and token.encode() in (data := path.read_bytes()):
                path.write_bytes(data.replace(token.encode(), redact(token).encode()))
                found.append(path)
            if token in name:
                new, n = path.with_name(redact(name)), 0
                while os.path.lexists(new):
                    n += 1
                    new = path.with_name(f"{redact(name)}.{n}")
                path.rename(new)
                names[path] = new.name
                found.append(path)

    def now(path):
        parts = path.relative_to(out).parts
        return "/".join(names.get(out.joinpath(*parts[:i + 1]), part) for i, part in enumerate(parts))
    return sorted({now(path) for path in found})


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
    report = {}
    try:
        runner = module.prepare if args.preparation else module.run
        report_name, report = runner(root, args.out.resolve())
        status = report.get("status", "PASS")
        (args.out / report_name).write_text(redact(json.dumps(report, ensure_ascii=False, indent=2)) + "\n",
                                            encoding="utf-8")
    except Exception:
        status = "FAIL"
        (args.out / "failure.txt").write_text(redact(traceback.format_exc()), encoding="utf-8")
        print(redact(traceback.format_exc()), end="", file=sys.stderr)
    if leaked := withheld(args.out):
        status = "FAIL"
        with (args.out / "failure.txt").open("a", encoding="utf-8") as failure:
            failure.write("the K16 lease token was in evidence files, now rewritten with the run's public ID: "
                          + ", ".join(leaked) + "\n")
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
                "source_snapshot_sha256": snapshot,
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
