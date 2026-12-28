"""Bind the original workspace, jobs, snapshot and service records in place."""
import sys


def run(root, output):
    sys.path.insert(0, str(root / "ci/v4"))
    from environment_consumer import exercise

    test = "tests/test_volume_handoff.py"
    extra = [test, "tests/support/fake_docker.py", "tests/unit/test_environment_snapshots.py",
             "deploy/sandbox/yuki-computer.sh", "src/yuki/sandbox/volume_handoff.py"]
    return exercise(root, "EXT-053", "env-volume-import.json", [test], extra,
                    ["live volume and OCI image", "Core forget policy and paid effects ledger"])
