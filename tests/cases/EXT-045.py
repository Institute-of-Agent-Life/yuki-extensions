"""Real Rust Host process discovery, permissions and reinstallation."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ci/v4"))
from assembled_backend import stage
from backend_release import RELEASE
from backend_lifecycle import INPUTS, owners


def run(root, output, *, preparation=False):
    return stage(root, "EXT-045", "install-restore-matrix.json", lambda host: owners(root, host),
                 needs=(*RELEASE, *INPUTS), preparation=preparation)


def prepare(root, output):
    return run(root, output, preparation=True)
