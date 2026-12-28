"""Install the importer next to the versioned API 10 monitor and replay an alpha.6 journal."""
import hashlib
import json
import sys


def run(root, output):
    sys.path.insert(0, str(root / "ci/v4"))
    import language_runner as lr
    from api10_bundle import UNIT, materialize
    from case_kit import held_slot

    held_slot(root, "EXT-059")
    place = lr.formal_place("ext-059", root=root, scope=(UNIT,))
    try:
        place.require(("python", "uv"))
        report, requirements, consumer = materialize(root / UNIT, place.work, "EXT-027")
        importer = (root / UNIT / "subscription_import.py").read_bytes()
        report["importer"] = hashlib.sha256(importer).hexdigest()
        (consumer / "src/subscription_import.py").write_bytes(importer)
        directory = place.work / "runtime"
        python = lr.env_python(directory)
        place.run(["uv", "venv", "--python", lr.interpreter(place.lock, place), directory], place.work)
        place.run(["uv", "pip", "install", "--python", python, "--only-binary", ":all:",
                   "--require-hashes", "-r", requirements], place.work)
        run = place.run([python, "-I", "-B", root / "tests/peers/installed_subscription_import.py", consumer],
                        place.work)
        report["consumer"] = json.loads(run["stdout"])
    finally:
        place.reclaim()
    if place.escapes() or place.residue() or place.left_running:
        raise RuntimeError("unreclaimed import workspace")
    return "subscription-import.json", report
