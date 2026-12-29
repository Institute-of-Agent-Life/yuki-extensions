import sys


def run(root, output):
    sys.path.insert(0, str(root / "ci/v4"))
    from manager_check import verify
    return "personal.json", verify(root, output, ["048"])
