import sys


def run(root, output):
    sys.path.insert(0, str(root / "ci/v4"))
    from personal_consumer import exercise
    return exercise(root, output, "EXT-018", "test_acp_adapter.py", "editor-acp-load.json", "acp-prompt-ownership.json")
