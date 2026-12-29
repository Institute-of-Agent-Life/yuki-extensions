"""EXT-082. Build release candidates under the inherited win Docker lease, then test installed bytes."""
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / name) for name in ("ci", "ci/v4", "tests/peers")]
from case_kit import Checks, held_slot
from deployment_bundle import deployment, file_hashes, verify_release
import installed_page_reader
import language_runner as lr
from package import build
import release_inputs
from release_source import COMMIT, VERSION

HANDBOOK = "handbook"
CONNECTOR = "packages/yuki-agent-connector"


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def assemble_python(root, assets):
    place = lr.formal_place("release-python", root=root, scope=(HANDBOOK, CONNECTOR))
    try:
        build_python = lr.build_env(place.work / "build", place, place.lock)
        for unit in (HANDBOOK, CONNECTOR):
            wheels = lr.python_wheel(root / unit, place.work / "dist" / unit, place, place.lock, build_python)
            release_inputs.verify(root / unit, wheels["wheel"])
            target = assets / unit
            target.mkdir(parents=True)
            for file in wheels.values():
                shutil.copyfile(file, target / file.name)
    finally:
        place.reclaim()
    if place.escapes():
        raise ValueError("Python build escaped the controlled workspace")


def consume_python(root, installed, source, output, work, checks):
    place = lr.formal_place("release-consumer", root=root, scope=(HANDBOOK, CONNECTOR))
    try:
        receipts = {}
        for unit in (HANDBOOK, CONNECTOR):
            (wheel,) = (installed / unit).glob("*.whl")
            receipts[unit] = release_inputs.verify(root / unit, wheel)
            release_inputs.rejection_cases(checks, root / unit, wheel, work)
            probe = [root / "tests/peers/installed_handbook.py", source / "CHANGELOG.md",
                     source / "tests/fixtures/handbook_questions.json", output / "installed-handbook.json"]
            if unit == CONNECTOR:
                probe = ["-m", "yuki_agent_connector", "--version"]
            done = lr.install_check(root / unit, wheel, place.work / unit, place, place.lock, probe)
            if done["exit_code"]:
                raise RuntimeError(done["stderr"])
            if unit == CONNECTOR:
                assert "0.10.14" in done["stdout"] + done["stderr"]
            receipts[unit]["installed"] = done["wheel"]
    finally:
        place.reclaim()
    if place.escapes():
        raise ValueError("Python install escaped the controlled workspace")
    return receipts


def validate(directory, manifest):
    if manifest["revision"] != COMMIT or manifest["version"] != VERSION:
        raise ValueError("unreviewed release source")
    if manifest["target"] != "linux/amd64" or (platform.system(), platform.machine()) != ("Linux", "x86_64"):
        raise ValueError("unsupported release platform")
    if manifest["sha256"] != file_hashes(directory):
        raise ValueError("corrupt release asset")
    worker = directory / "web-fetch/yuki-web-fetch"
    with worker.open("rb") as binary:
        header = binary.read(20)
    if header[:6] != b"\x7fELF\x02\x01" or header[18:20] != b"\x3e\x00":
        raise ValueError("wrong binary platform")


def run(root, output):
    if not __debug__:
        raise RuntimeError("acceptance requires assertions")
    slot = held_slot(root, "EXT-082")
    checks = Checks()
    source = root / ".release-input"
    with tempfile.TemporaryDirectory(prefix="ext-082-") as temp:
        work = Path(temp)
        assets = work / "assets"
        assets.mkdir()
        deploy = deployment(source, assets / "deployment", work,
                            root / CONNECTOR / "src/yuki_agent_connector/__init__.py")
        assemble_python(root, assets)
        # Warm the hash-checked registry cache used by the isolated release build.
        subprocess.run(["cargo", "fetch", "--locked"], cwd=root, check=True)
        package = build(root, "web-fetch", assets / "web-fetch")
        assert package["source"]["baseline"] == COMMIT and not package["published"]
        manifest = dict(**deploy["metadata"],
                        target="linux/amd64", published=False, sha256=file_hashes(assets))
        archive = work / "candidate.zip"
        with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_DEFLATED) as bundle:
            for name in manifest["sha256"]:
                bundle.write(assets / name, name)
            bundle.writestr("yuki-release.json", json.dumps(manifest, sort_keys=True))
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        installed = work / "consumer"
        with zipfile.ZipFile(archive) as bundle:
            if json.loads(bundle.read("yuki-release.json")) != manifest:
                raise ValueError("manifest round trip failed")
            bundle.extractall(installed, members=list(manifest["sha256"]))
        validate(installed, manifest)
        verify_release(installed / "deployment", deploy["metadata"])
        for key, value in (("target", "linux/arm64"), ("revision", "0"*40), ("sha256", {})):
            try:
                validate(installed, {**manifest, key: value})
            except ValueError as exc:
                checks.check("reject " + key, True, observed=str(exc))
            else:
                raise AssertionError("accepted wrong " + key)
        python = consume_python(root, installed, source, output, work, checks)
        (installed / "web-fetch/yuki-web-fetch").chmod(0o755)
        page = installed_page_reader.verify(installed / "web-fetch")
        validate(installed, manifest)
        assert not checks.failures()
        assert hashlib.sha256(archive.read_bytes()).hexdigest() == digest
        # Optional, same-slot consumers use the original verified ZIP, never a reconstructed package.
        retained = os.environ.get("YUKI_EXT_082_ZIP")
        if retained:
            target = output / "packages/candidate.zip"
            if Path(retained) != target or target.parent.is_symlink():
                raise ValueError("YUKI_EXT_082_ZIP must be the absolute output/packages/candidate.zip")
            target.parent.mkdir(exist_ok=True)
            with archive.open("rb") as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst)
            with target.open("rb") as stored:
                if hashlib.file_digest(stored, "sha256").hexdigest() != digest:
                    raise ValueError("retained candidate differs")
    base = json.loads((root / "compat/stable-1.0/freeze.json").read_bytes())
    write(output / "polyglot-release-schema.json", manifest)
    write(output / "immutable-consumer-witness.json",
          dict(candidate_sha256=digest, python=python, deployment=deploy, refused=checks.rows))
    write(output / "base-consumer-witness.json", dict(reader=page, worker_package=package["artifacts"]))
    write(output / "b0-witness-history-index.json",
          dict(historical_only=True, freeze=base["evidence_commit"], prior_sha256=base["witness_sha256"]))
    write(output / "release-retention-receipt.json",
          dict(published=False, candidate_sha256=digest, retained="packages/candidate.zip" if retained else "hashes and test receipts only",
               temporary_directory_removed=not work.exists()))
    return "release-check.json", dict(slot=slot, scope="local candidate; fixture Host and HTTP origin",
                                      published=False, logical_operations=["read_webpage"], checks=checks.rows)
