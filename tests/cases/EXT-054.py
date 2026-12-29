"""Install the Rust handoff tool. Both replays target the same immutable destination."""
import json
import subprocess
import sys


def run(root, output):
    sys.path.insert(0, str(root / "ci"))
    from package import build
    package = output / "participation"
    metadata = build(root, "participation", package)
    source, target = output / "snapshot.json", output / "result.json"
    source.write_text(json.dumps({"snapshot_at": "2026-12-27T00:00:00Z", "autonomy_bindings": [
        dict(conversation_id="g", generation=1, master_enabled=True, external_enabled=False,
             effective_owner="legacy", revision=7, controller_epoch=8)],
        "runtime_config_overrides": [{"config_key": "conversation.autonomous_presence_window_seconds"}],
        "autonomy_initiative_runs": [dict(id="work", space_id=None, owner="timer", generation=1,
                                          controller_epoch=0, feedback_sequence=2)],
        "memory_tool_receipts": [{"initiative_run_id": "work", "source_event_ids_json": "[1]"}]}))
    command = [package / "participation-handoff", source, target]
    subprocess.run(command, check=True)
    previous = target.read_bytes()
    subprocess.run(command, check=True)
    assert previous == target.read_bytes()
    result = json.loads(previous)
    assert result["autonomy_bindings"][0]["effective_owner"] == "off"
    assert not result["runtime_config_overrides"]
    for field in ("autonomy_initiative_runs", "memory_tool_receipts"):
        assert result[field] == json.loads(source.read_bytes())[field]
    return "participation-handoff.json", {"projected": result, "binary": metadata["artifacts"]["participation-handoff"]}
