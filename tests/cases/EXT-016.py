import sys


def run(root, output):
    sys.path.insert(0, str(root / "ci/v4"))
    from personal_consumer import exercise
    return exercise(root, output, "EXT-016", "test_resync.py", "client-resync.json", "sse-active-root-sync.json")
