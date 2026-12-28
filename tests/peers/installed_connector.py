"""Produce a hello from a pinned historical library or the installed candidate wheel."""
import json
from pathlib import Path
import sys

directory, version, expected = sys.argv[1:]
if expected:
    sys.path.insert(0, expected)
from yuki_agent_connector import __file__, __version__
from yuki_agent_connector.config import Config
from yuki_agent_connector.connector import Connector
from yuki_agent_connector.journal import Journal

assert Path(__file__).resolve().is_relative_to(expected or sys.prefix)
assert __version__ == version
journal = Journal(Path(directory) / "journal.sqlite3", namespace="fixture-device")
try:
    config = Config("ws://127.0.0.1/agents/v1/connect", "fixture-device", "not-a-credential")
    print(json.dumps(Connector(config, journal).hello()))
finally:
    journal.close()
