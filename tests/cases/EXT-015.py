"""Exercise Client 21. Keep Client 9 preparation available for comparison."""
import sys


def prepare(root, output):
    sys.path.insert(0, str(root / 'tests/peers'))
    from client_selected import exercise
    return exercise(root, output)



def run(root, output):
    sys.path.insert(0, str(root / "ci/v4"))
    from personal_consumer import exercise
    return exercise(root, output, "EXT-015", "test_entries.py", "personal-entries.json")
