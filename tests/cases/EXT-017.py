import sys


def run(root, output):
    sys.path.insert(0, str(root / "ci/v4"))
    from personal_consumer import exercise
    return exercise(root, output, "EXT-017", "test_work.py", "cross-entry-input.json", "private-work-move.json")
