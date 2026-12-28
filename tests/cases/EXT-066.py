"""Only generated data is opened. No live plugin directory or Host profile is searched."""
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import tempfile
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ci/v4"))
from case_kit import held_slot
from plugin_handoff import Approval, inspect_namespace


def fixture(path, plugin):
    db = sqlite3.connect(path)
    try:
        db.executescript("""
        CREATE TABLE plugin_installations(plugin_id TEXT,version TEXT,plugin_api TEXT,
            manifest_hash TEXT,enabled INTEGER,approved_permissions_json TEXT);
        CREATE TABLE plugin_state(plugin_id TEXT,namespace TEXT,key TEXT,value_json TEXT,version INTEGER);
        CREATE TABLE plugin_config_values(plugin_id TEXT,id INTEGER,key TEXT,value_json TEXT,version INTEGER);
        CREATE TABLE plugin_agent_sessions(session_id TEXT,plugin_id TEXT,canonical_owner_person_id TEXT,
            canonical_space_id TEXT,status TEXT,next_sequence INTEGER);
        CREATE TABLE plugin_agent_messages(id INTEGER,session_id TEXT,sequence INTEGER,role TEXT,content TEXT);
        CREATE TABLE plugin_notification_outbox(plugin_id TEXT,notification_id TEXT,part_key TEXT);
        """)
        db.execute("INSERT INTO plugin_installations VALUES(?,?,?,?,?,?)",
                   (plugin, "1", "1", sha256(plugin.encode()).hexdigest(), 1, '["storage.private"]'))
        db.execute("INSERT INTO plugin_state VALUES(?,?,?,?,?)", (plugin, "prefs", "key", "synthetic-private", 3))
        db.execute("INSERT INTO plugin_config_values VALUES(?,?,?,?,?)", (plugin, 1, "color", "synthetic-private", 2))
        db.execute("INSERT INTO plugin_agent_sessions VALUES(?,?,?,?,?,?)", ("same", plugin, "owner", None, "active", 2))
        db.execute("INSERT INTO plugin_agent_messages VALUES(?,?,?,?,?)", (1, "same", 1, "user", "synthetic-private"))
        db.execute("INSERT INTO plugin_notification_outbox VALUES(?,?,?)", (plugin, "old", "part"))
        db.commit()
    finally:
        db.close()


def run(root, output):
    if not __debug__:
        raise RuntimeError("acceptance requires assertions")
    slot = held_slot(root, "EXT-066")
    with tempfile.TemporaryDirectory() as folder:
        files = {p: Path(folder) / (p + ".db") for p in ("alpha", "beta", "code", "third")}
        for plugin, path in files.items():
            fixture(path, plugin)
        before = {f.name: sha256(f.read_bytes()).hexdigest() for f in Path(folder).iterdir()}
        live = {}
        def view(plugin, *, namespace=None, forgotten=()):
            return inspect_namespace(files[plugin], namespace or plugin, current=live.get,
                                     session_allowed=lambda owner, space: (owner, space) == ("owner", None),
                                     forgotten=forgotten)
        assert view("third")["status"] == "reader_pending"
        for plugin in ("alpha", "beta", "code"):
            live[plugin] = Approval("1", "1", sha256(plugin.encode()).hexdigest(),
                                    frozenset({"storage.private", "agent.session"}))
        assert view("code")["status"] == "retired"
        assert view("alpha", namespace="beta")["status"] == "quarantined"
        alpha = view("alpha")
        beta = view("beta")
        assert alpha["sessions"][0]["messages"] == [(1, 1, "user")]
        assert alpha["sessions"][0]["key"] != beta["sessions"][0]["key"]
        assert alpha["storage"] == [("alpha", "prefs", "key", 3)]
        assert alpha["config"] == [(1, "color", 2)]
        assert alpha["operations"] == [("old", "part")] and not alpha["dispatch"]
        assert "synthetic-private" not in json.dumps(alpha)
        assert view("alpha", forgotten={"same"})["sessions"] == []
        assert not inspect_namespace(files["alpha"], "alpha", current=live.get,
                                     session_allowed=lambda *_: False)["sessions"]
        for old in (None, Approval("1", "1", "bad", frozenset({"agent.session"})),
                    Approval("1", "old", live["alpha"].manifest, frozenset({"agent.session"}))):
            live["alpha"] = old
            assert view("alpha")["status"] in {"reader_pending", "quarantined"}
            assert not view("alpha")["sessions"]
        after = {f.name: sha256(f.read_bytes()).hexdigest() for f in Path(folder).iterdir()}
        assert before == after
    return "plugin-namespace-import.json", dict(slot=slot, source="synthetic closed SQLite snapshots",
        separate_namespaces=2, unchanged_files=len(after), old_operations_dispatched=0,
        pending=["unknown third-party readers", "Host approval and installed Desktop"])
