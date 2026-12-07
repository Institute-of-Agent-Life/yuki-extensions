"""A workspace member still packages alone: the one path it may name outside its folder, its signed SDK
crate, is judged once from the parsed manifest for validation and packaging both; its build copy is never
inside the unit and is its own workspace in Cargo's view; and a plain unit fetches its locked crates for the
target it builds before its offline test, so it packages from a cold cache, and from an offline cache that holds
only the host's crates. Cargo is a fake here: nothing compiles."""
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ci"))
import package  # noqa: E402
from units import BoundaryError, load_catalog, packaged, validate_unit  # noqa: E402

VERSION = "1.0.0-alpha.17"
HOST = "aarch64-apple-darwin"  # the host the fake rustc -vV names
VENDOR = f"../../vendor/yuki-plugin-sdk-{VERSION}"
REGISTRY = "registry+https://github.com/rust-lang/crates.io-index"
# The same dependency, in the forms TOML allows: key order, spacing, a comment, a table of its own.
FORMS = {
    "inline": f'yuki-plugin-sdk = {{ version = "={VERSION}", path = "{VENDOR}" }}\n',
    "path first": f'yuki-plugin-sdk = {{ path = "{VENDOR}", version = "={VERSION}" }}\n',
    "tight, with a comment": f'"yuki-plugin-sdk"={{path="{VENDOR}",version="={VERSION}"}} # the signed SDK\n',
    "features": f'yuki-plugin-sdk = {{ features = ["host"], path = "{VENDOR}", version = "={VERSION}" }}\n',
    "table": f'\n[dependencies.yuki-plugin-sdk]\npath = "{VENDOR}"\nversion = "={VERSION}"\n',
}


def sdk_crate():
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        for name, text in {"Cargo.toml": f'[package]\nname = "yuki-plugin-sdk"\nversion = "{VERSION}"\n',
                           "src/lib.rs": ""}.items():
            body = text.encode()
            info = tarfile.TarInfo(f"yuki-plugin-sdk-{VERSION}/{name}")
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
    return data.getvalue()


def repository(root, dependency="", *, contract=True, member=True, registry=()):
    """A root workspace holding plugins/demo, with its catalog entry and, when contract, the signed SDK
    contract and crate it pins. registry: (name, version) crates its lock takes from crates.io."""
    crate = sdk_crate()
    digest = hashlib.sha256(crate).hexdigest()
    packages = ['[[package]]\nname = "demo"\nversion = "0.1.0"\n']
    if dependency:
        packages.append(f'[[package]]\nname = "yuki-plugin-sdk"\nversion = "{VERSION}"\nsource = "{REGISTRY}"\n'
                        f'checksum = "{digest}"\n')
    for name, version in registry:
        packages.append(f'[[package]]\nname = "{name}"\nversion = "{version}"\nsource = "{REGISTRY}"\n'
                        f'checksum = "{"1" * 64}"\n')
    files = {
        "Cargo.toml": '[workspace]\nresolver = "3"\nmembers = ' + ('["plugins/demo"]' if member else "[]") + "\n",
        "plugins/demo/Cargo.toml": '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2024"\n\n[dependencies]\n'
                                   + dependency,
        "plugins/demo/Cargo.lock": "version = 4\n\n" + "\n".join(packages),
        "plugins/demo/rust-toolchain.toml": '[toolchain]\nchannel = "1.96.0"\n',
        "plugins/demo/LICENSE": "Test-only fixture.\n",
        "plugins/demo/src/main.rs": "fn main() {}\n",
        "catalog/demo.json": json.dumps({
            "unit_id": "demo", "kind": "plugin", "path": "plugins/demo", "ecosystem": "rust", "version": "0.1.0",
            "tag_prefix": "demo/v", "license": "MIT", "notices": ["LICENSE"],
            "source": {"sdk_contract": "compat/demo/source.lock.json"} if contract else {"kind": "test-only"}}),
        "compat/demo/source.lock.json": json.dumps({"sdk": {"rust": VERSION}, "rust_crate_sha256": digest}),
    }
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    (root / f"compat/demo/yuki-plugin-sdk-{VERSION}.crate").write_bytes(crate)
    (root / "vendor").mkdir()
    with tarfile.open(fileobj=io.BytesIO(crate), mode="r:gz") as archive:
        archive.extractall(root / "vendor", filter="data")
    return load_catalog(root)["demo"]


class Cargo:
    """A fake cargo and rustc for package.build: it records each command with the build copy's manifest as cargo
    would read it, reports a workspace root and the host, and keeps a cache. A cold one is empty until cargo fetch
    --locked fills it. A host-only one holds the host's crates and no network reaches past it, as an offline
    mirror of one platform: a fetch for every target fails there on the other platforms' crates."""

    def __init__(self, workspace=None, cold=False, host_only=False):
        self.calls, self.workspace, self.cold, self.host_only, self.fetched = [], workspace, cold, host_only, False

    def __call__(self, command, cwd=None, env=None, text=None, capture_output=None, **_):
        cwd = Path(cwd)
        manifest = tomllib.loads((cwd / "Cargo.toml").read_text(encoding="utf-8")) if (cwd / "Cargo.toml").is_file() else None
        self.calls.append({"command": command, "cwd": cwd, "manifest": manifest})
        if command[:2] == ["rustc", "--version"]:
            return subprocess.CompletedProcess(command, 0, f"rustc 1.96.0\nhost: {HOST}\nrelease: 1.96.0\n", "")
        if command[:2] == ["cargo", "locate-project"]:
            return subprocess.CompletedProcess(command, 0, f"{self.workspace or cwd / 'Cargo.toml'}\n", "")
        target = command[command.index("--target") + 1] if "--target" in command else None
        if command[:2] == ["cargo", "fetch"] and self.host_only and target != HOST:
            return subprocess.CompletedProcess(command, 101, "", "error: windows-sys v0.61.2 is not in the offline cache")
        if command[:2] == ["cargo", "fetch"]:
            self.fetched = "--locked" in command
            return subprocess.CompletedProcess(command, 0 if self.fetched else 101, "", "")
        if self.cold and not self.fetched and "--offline" in command:
            return subprocess.CompletedProcess(command, 101, "", "error: no matching package found (offline)")
        if command[:2] == ["cargo", "build"]:
            release = Path(command[command.index("--target-dir") + 1]) / "release"
            release.mkdir(parents=True, exist_ok=True)
            (release / "demo").write_bytes(b"fixture binary")
        return subprocess.CompletedProcess(command, 0, "", "")

    def ran(self, verb):
        return [call for call in self.calls if call["command"][:2] == ["cargo", verb]]


class SdkPath(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def fresh(self, name):
        root = self.root / name.replace(" ", "-").replace(",", "")
        root.mkdir()
        return root

    def test_every_form_of_the_member_dependency_validates_and_packages_by_version(self):
        for form, dependency in FORMS.items():
            with self.subTest(form=form):
                root = self.fresh(form)
                unit = repository(root, dependency)
                validate_unit(root, unit)
                text = (root / "plugins/demo/Cargo.toml").read_text(encoding="utf-8")
                expected = tomllib.loads(text)
                del expected["dependencies"]["yuki-plugin-sdk"]["path"]
                found = tomllib.loads(packaged(text))
                if isinstance(found["dependencies"]["yuki-plugin-sdk"], str):  # cargo reads "=V" as {version = "=V"}
                    found["dependencies"]["yuki-plugin-sdk"] = {"version": found["dependencies"]["yuki-plugin-sdk"]}
                self.assertEqual(found, expected)

    def test_the_build_copy_takes_the_sdk_by_version_from_the_unit_lock(self):
        for form, dependency in FORMS.items():
            with self.subTest(form=form):
                root = self.fresh(form)
                repository(root, dependency)
                cargo = Cargo()
                with mock.patch.object(package.subprocess, "run", cargo):
                    package.build(root, "demo", root / "out")
                # What cargo test read in the copy: the SDK by version alone, as cargo reads either form.
                taken = [dependency if isinstance(dependency, dict) else {"version": dependency} for dependency in (
                    call["manifest"]["dependencies"]["yuki-plugin-sdk"] for call in cargo.ran("test"))]
                declared = tomllib.loads((root / "plugins/demo/Cargo.toml").read_text(encoding="utf-8"))
                self.assertEqual(taken, [{key: value for key, value in declared["dependencies"]["yuki-plugin-sdk"].items()
                                          if key != "path"}])

    def test_no_other_unit_keeps_a_path_out_of_its_folder(self):
        cases = {"no SDK contract": dict(contract=False), "not a workspace member": dict(member=False),
                 "another version": dict(dependency=FORMS["inline"].replace(f'"={VERSION}"', '"=1.0.0-alpha.14"')),
                 "another folder": dict(dependency=FORMS["inline"].replace(VENDOR, "../../vendor/other"))}
        for name, change in cases.items():
            with self.subTest(case=name):
                root = self.fresh(name)
                unit = repository(root, **{"dependency": FORMS["inline"], **change})
                with self.assertRaises(BoundaryError):
                    validate_unit(root, unit)
                cargo = Cargo()
                with mock.patch.object(package.subprocess, "run", cargo), self.assertRaises(BoundaryError):
                    package.build(root, "demo", root / "out")
                self.assertEqual(cargo.calls, [])


class Staging(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_a_build_copy_inside_the_unit_is_refused_before_it_is_made(self):
        repository(self.root, FORMS["inline"])
        inside = self.root / "plugins/demo/scratch"
        inside.mkdir()
        cargo = Cargo()
        with mock.patch.object(package.tempfile, "tempdir", str(inside)), \
                mock.patch.object(package.shutil, "copytree", side_effect=AssertionError("copied into itself")), \
                mock.patch.object(package.subprocess, "run", cargo):
            with self.assertRaisesRegex(ValueError, "inside the unit"):
                package.build(self.root, "demo", self.root / "out")
        self.assertEqual(cargo.calls, [])

    def test_a_build_copy_cargo_takes_into_another_workspace_is_refused_before_any_build(self):
        repository(self.root, FORMS["inline"])
        cargo = Cargo(workspace=self.root / "Cargo.toml")
        with mock.patch.object(package.subprocess, "run", cargo):
            with self.assertRaisesRegex(ValueError, "own workspace"):
                package.build(self.root, "demo", self.root / "out")
        self.assertEqual(len(cargo.ran("locate-project")), 1)
        self.assertEqual(cargo.ran("test") + cargo.ran("build"), [])


class ColdCache(unittest.TestCase):
    def test_a_plain_unit_packages_from_a_cold_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repository(root, 'itoa = "=1.0.18"\n', contract=False, registry=[("itoa", "1.0.18")])
            cargo = Cargo(cold=True)
            with mock.patch.object(package.subprocess, "run", cargo):
                package.build(root, "demo", root / "out")
            verbs = [call["command"][1] for call in cargo.calls if call["command"][0] == "cargo"]
            self.assertLess(verbs.index("fetch"), verbs.index("test"))
            self.assertIn("--locked", cargo.ran("fetch")[0]["command"])
            self.assertEqual((root / "out/demo").read_bytes(), b"fixture binary")

    def test_a_plain_unit_packages_from_an_offline_cache_holding_only_the_hosts_crates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repository(root, 'itoa = "=1.0.18"\n', contract=False,
                       registry=[("itoa", "1.0.18"), ("windows-sys", "0.61.2")])
            cargo = Cargo(host_only=True)
            with mock.patch.object(package.subprocess, "run", cargo):
                package.build(root, "demo", root / "out")
            self.assertEqual((root / "out/demo").read_bytes(), b"fixture binary")


if __name__ == "__main__":
    unittest.main()
