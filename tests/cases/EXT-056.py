import sys


def run(root, output):
    sys.path.insert(0, str(root / "tests/peers"))
    from drawing_host import installed
    return "drawing-history.json", installed(root, "EXT-056")
