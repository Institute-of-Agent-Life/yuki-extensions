"""Installed Connector transfer/terminal cases and the server's independent computer grants."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ci/v4"))
from wire_consumer import verify

FILES = {
    "test_local_file_transfers.py": "9ccd47d8c116c898ffd146ce8b78741fa471f2fe9c77fbc602a279a6acc89b95",
    "test_local_device_connector.py": "f65ad52adc38ff29be639406e8760d8d5f39faba54dc47cb5c0ab697b9f792bb",
    "test_local_terminal_edges.py": "bfbdf253f010f48d7fdd3cf6cb5e4b1e40739c7878db08478243e16717efe3a5",
}


def run(root, output):
    return verify(root, output, "EXT-014", additional=FILES)
