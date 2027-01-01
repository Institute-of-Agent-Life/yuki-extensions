"""Profile and snapshot behavior against the original Manager with its fixture engine."""
import hashlib
import json
import sys


def run(root, output):
    sys.path.insert(0, str(root / "ci/v4"))
    from environment_consumer import BRIDGE, UNIT, exercise
    from case_kit import held_slot

    inputs = {
        "tests/support/fake_docker.py": "0187a13c260dde05d8e4ace6cfc4644c87b06dbaada6a292b809e2fe0fc5b5fe",
        "tests/unit/test_sandbox_profiles.py": "0e228db36280d1d1eaffb1d5a7fdd0d314b0435cfed0e9dfcd6c4bcaf16eccf1",
        "tests/unit/test_environment_snapshots.py": "93c199b59de846d8566e3333281b2b4a6f467747ebc546efd09d76d1710f4e31",
        "tests/unit/test_computer_lifecycle.py": "50950afd5c9a0de2fde3b292de2d9255976569fa7ae246a936d6c10905095d51",
        "deploy/sandbox/yuki-computer.sh": "5b4cd4d80b0d131584e0864037af80c33b6de5571c6517baeb6c10cb2a4dcce4",
    }
    for path, expected in inputs.items():
        if hashlib.sha256((root / UNIT / path).read_bytes()).hexdigest() != expected:
            raise ValueError("unreviewed environment fixture: " + path)
    cli = "tests/test_runtime_selection.py"
    bridge = "tests/test_host_bridge.py::test_"
    screens = [bridge + "screen_picture_is_published_in_parts", bridge + "large_status_names_what_it_left_out",
               bridge + "missing_display_or_browser_is_said_and_a_lost_input_is_unknown"]
    suites = [path for path in inputs if path.startswith("tests/unit/")]
    name, result = exercise(root, "EXT-077", "sandbox-tier-matrix.json",
                            [*suites, cli, *screens, "-k", "not test_s32_a_rotated_snapshot_is_a_valid_client_view"],
                            [*inputs, cli, *BRIDGE], ["S32 Client API view", "live OCI, proxy and gVisor",
                                             "headed and headless browser", "PDF and installed tools"])
    result["engine"] = "fixture Docker and rsync"
    for artifact, keys in [("snapshot-restore-effects", ("snapshot", "restore", "rebuild")),
                           ("proxy-effective-state", ("proxy", "network_check"))]:
        cases = [test for test in result["tests"] if any(key in test for key in keys)]
        if not cases:
            raise ValueError("missing " + artifact)
        (output / (artifact + ".json")).write_text(json.dumps({"engine": result["engine"], "tests": cases}))
    (output / "oci-budget.json").write_text(json.dumps({
        "slot": held_slot(root, "EXT-077"), "oci_image_builds": 0, "engine": result["engine"],
        "actual_oci_peak": None,
    }))
    return name, result
