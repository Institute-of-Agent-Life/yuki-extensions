"""Service policy, Manager recovery and workspace transfer receipts."""
import hashlib
import sys


def run(root, output):
    sys.path.insert(0, str(root / "ci/v4"))
    from environment_consumer import BRIDGE, UNIT, exercise

    launcher = "deploy/sandbox/yuki-computer.sh"
    if hashlib.sha256((root / UNIT / launcher).read_bytes()).hexdigest() != "5b4cd4d80b0d131584e0864037af80c33b6de5571c6517baeb6c10cb2a4dcce4":
        raise ValueError("unreviewed environment launcher")
    tests = [
        "tests/test_workspace_replay.py",
        "tests/unit/test_workspace_files.py",
        "tests/unit/test_sandbox_service_publication.py",
        "tests/unit/test_terminal_environment.py::test_services_keep_real_policy_without_count_or_attempt_caps",
        "tests/unit/test_terminal_environment.py::test_recovery_preserves_installed_image_and_uses_admin_execd",
        "tests/unit/test_terminal_environment.py::test_recovery_observes_legacy_package_intent_without_new_dispatch",
        "tests/test_host_bridge.py::test_copy_reads_its_receipt_before_the_source",
        "tests/test_host_bridge.py::test_unconfirmed_copy_is_unknown_and_an_unreadable_source_writes_nothing",
    ]
    return exercise(root, "EXT-021", "environment-isolation.json", tests, [tests[0], launcher, *BRIDGE],
                    ["live browser and DNS recovery", "end-to-end delivery via Host"])
