"""Build one release unit from its own locked manifest, never a sibling."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from contextlib import ExitStack

from handshake_cargo import vendor_sdk
from rust_cache import build_root, plan as cache_plan, project_directory
from units import inside, load_catalog, packaged, validate_unit, workspace_sdk

if str(Path(__file__).with_name("v4")) not in sys.path:
    sys.path.insert(0, str(Path(__file__).with_name("v4")))
import language_runner  # noqa: E402
from case_kit import lease_places, public  # noqa: E402


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def record(path: Path, value) -> None:
    """value written as JSON with the K16 lease token this process holds named by its public run ID: on hjw the token
    names the run's folder, so a command, its working folder or its output can carry it."""
    path.write_text(json.dumps(public(value, lease_places()), indent=2) + "\n", encoding="utf-8")


def stage(root: Path, unit: dict, build_path: Path, env: dict) -> None:
    """Copy a Rust unit to build_path, outside the unit, to build alone there from its own manifest and lock:
    the SDK by version where the extensions workspace names it by path, the signed SDK crate vendored, and
    Cargo taking the copy as a workspace of its own, not as part of one around build_path."""
    path = inside(root, unit["path"])
    if build_path.resolve().is_relative_to(path.resolve()):
        raise ValueError(f"the build copy of {unit['unit_id']} would be inside the unit it copies; "
                         "use a temporary folder outside it")
    shutil.copytree(path, build_path, ignore=shutil.ignore_patterns("target", "._*"))
    manifest = build_path / "Cargo.toml"
    text = manifest.read_text(encoding="utf-8")
    if workspace_sdk(root, unit, tomllib.loads(text)):
        manifest.write_text(packaged(text), encoding="utf-8")
    if contract := unit["source"].get("sdk_contract"):
        contract_path = inside(root, contract)
        sdk = json.loads(contract_path.read_bytes())
        crate = contract_path.parent / f"yuki-plugin-sdk-{sdk['sdk']['rust']}.crate"
        if sha256(crate) != sdk["rust_crate_sha256"]:
            raise ValueError("plugin SDK crate digest mismatch")
        vendor_sdk(crate, build_path, build_path / "Cargo.lock")
    found = subprocess.run(["cargo", "locate-project", "--workspace", "--message-format", "plain"],
                           cwd=build_path, env=env, text=True, capture_output=True)
    if found.returncode:  # cargo could not read the copy: a failure, not a verdict on its workspace
        raise RuntimeError(f"cargo locate-project failed in the build copy of {unit['unit_id']}: "
                           + found.stderr.strip())
    if Path(found.stdout.strip()).resolve() != manifest.resolve():
        raise ValueError(f"cargo takes the build copy of {unit['unit_id']} into the workspace at "
                         f"{found.stdout.strip()}, not as its own workspace")


def build(root: Path, ident: str, output: Path, *, test_evidence: Path | None = None) -> dict:
    units = load_catalog(root)
    if ident not in units:
        raise ValueError(f"unknown release unit: {ident}")
    unit = units[ident]
    validate_unit(root, unit)
    path = inside(root, unit["path"])
    output = output.resolve()
    if output.exists() and any(output.iterdir()):
        raise ValueError("use an empty output directory; published artifacts are immutable")
    output.mkdir(parents=True, exist_ok=True)
    if unit["ecosystem"] == "oci":
        from oci_package import build_source
        return build_source(root, unit, output)
    build_path = path
    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "VIRTUAL_ENV"}}
    transcripts = []
    with ExitStack() as stack:
        if unit["ecosystem"] == "python":
            # The language runner's path, in a place under the precheck every EXT-073 stage passes: this process's
            # environment refused when a cache, temporary folder or venv leaves the controlled roots, a HOME and XDG
            # roots of the build's own, the toolchain the lock pins, its locked build environment, and the
            # interpreter named on every uv command, so no .python-version above the unit chooses another.
            place = language_runner.formal_place(f"package-{ident}", root=root, scope=(unit["path"],))
            try:
                language_runner.python_wheel(path, output, place, place.lock)
            except language_runner.CommandFailed:
                record(output / "build-failure.json", place.commands)
                raise
            finally:
                transcripts.extend(place.commands)
                place.reclaim()  # Refused when the place is not removed: no manifest then
            if place.escapes():
                raise language_runner.Refused(f"the build of {ident} wrote where it must not: "
                                              + "; ".join(place.escapes()))
            commands = []
        else:
            target = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="yuki-rust-build-")))
            build_path = target / "unit"
            if cache_root := env.get("YUKI_RUST_CACHE_ROOT"):
                cache = cache_plan(root, unit)
                cache_root = Path(cache_root).resolve()
                target = cache_root / "target" / ident / cache["digest"]
                project = stack.enter_context(project_directory(build_root(), ident, cache["digest"]))
                build_path = project / "unit"
            # A copy builds alone, from the unit's own manifest and lock, out of the workspace that holds it.
            stage(root, unit, build_path, env)
            commands = [["rustc", "--version", "--verbose"],
                        ["cargo", "--version"],
                        # The unit's verified lock fills a cold cache for the target this build makes, so its
                        # tests run offline, also where a cache holds only that target's crates.
                        ["cargo", "fetch", "--locked"],
                        ["cargo", "test", "--locked", "--offline", "--target-dir", str(target)],
                        ["cargo", "build", "--locked", "--release", "--target-dir", str(target)]]
        for command in commands:
            if command[:2] == ["cargo", "fetch"]:  # the host the first command, rustc -vV, named
                command = [*command, "--target", re.search(r"^host: (\S+)$", transcripts[0]["stdout"], re.M)[1]]
            command_env = env
            if test_evidence is not None and command[:2] == ["cargo", "test"]:
                command_env = {**env, "YUKI_UNIT_TEST_EVIDENCE": str(test_evidence)}
            result = subprocess.run(command, cwd=build_path, env=command_env, text=True, capture_output=True)
            transcripts.append({"command": command, "exit_code": result.returncode,
                                "stdout": result.stdout, "stderr": result.stderr})
            if result.returncode:
                record(output / "build-failure.json", transcripts)
                raise RuntimeError(f"build failed: {command}; see {output / 'build-failure.json'}")
        if unit["ecosystem"] == "rust":
            metadata = __import__("tomllib").loads((path / "Cargo.toml").read_text(encoding="utf-8"))
            binaries = metadata.get("bin", [{"name": metadata["package"]["name"]}])
            for binary in binaries:
                name = binary["name"] + (".exe" if os.name == "nt" else "")
                shutil.copy2(target / "release" / name, output / name)
            for notice in [*unit["notices"], *unit.get("runtime_files", [])]:
                dest = output / notice
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(inside(path, notice), dest)
            shutil.copy2(path / "Cargo.lock", output / "Cargo.lock")
            shutil.copy2(path / "rust-toolchain.toml", output / "rust-toolchain.toml")
    # The whole final package root, scanned as the language runner scans the packages it keeps.
    if left := language_runner.leftovers(output):
        raise language_runner.Refused(f"the final package root of {ident} holds dependencies or caches: "
                                      + ", ".join(left))
    artifacts = {p.relative_to(output).as_posix(): sha256(p) for p in sorted(output.rglob("*"))
                 if p.is_file() and p.name != ".gitignore"
                 and not any(part.startswith("._") for part in p.relative_to(output).parts)}
    result = {"unit_id": ident, "version": unit["version"], "release_tag": unit["tag_prefix"] + unit["version"],
              "published": False, "manifest_sha256": sha256(path / ("pyproject.toml" if unit["ecosystem"] == "python" else "Cargo.toml")),
              "lock_sha256": sha256(path / ("uv.lock" if unit["ecosystem"] == "python" else "Cargo.lock")),
              "source": unit["source"], "license": unit["license"], "artifacts": artifacts, "commands": transcripts}
    record(output / "package-manifest.json", result)
    return public(result, lease_places())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--unit", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(build(args.root, args.unit, args.out), indent=2))


if __name__ == "__main__":
    main()
