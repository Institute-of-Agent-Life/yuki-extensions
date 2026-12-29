import sys


def run(root, output):
    sys.path.insert(0, str(root / "tests/peers"))
    from gateway_main import verify
    return "gateway-080.json", verify(root, output, None, ["participation"])
