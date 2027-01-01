import sys


def run(root, output):
    sys.path.insert(0, str(root / "ci/v4"))
    from manager_check import verify
    from yuki_cli_check import verify as verify_command
    name, report = "management.json", verify(root, output, ["039"])
    report["yuki_command"] = verify_command(root, output)
    return name, report
