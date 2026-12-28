"""Exercise the actual control store and RFB parser, without a fake desktop server."""
import sys


def run(root, output):
    sys.path.insert(0, str(root / "ci/v4"))
    from environment_consumer import exercise

    tests = ["tests/test_display_channel.py", "tests/unit/test_computer_control.py", "-k",
             "not terminal_wire_inherits"]
    return exercise(root, "EXT-022", "desktop-control-trace.json", tests,
                    [tests[0], "src/yuki/sandbox/display_channel.py"],
                    ["original database terminal Work attribution", "paired Host WebSocket",
                     "live headed Chromium, JPEG, Unicode and downloads"])
