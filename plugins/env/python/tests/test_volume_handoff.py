"""Use the original Manager DB, workspace and snapshot tree. Only Docker is a fixture."""
import json
from uuid import uuid4

import pytest
from tests.unit.test_environment_snapshots import no_execd, snapshot, started
from yuki.sandbox.volume_handoff import bind_volume


async def test_handoff_keeps_versions_and_receipts_without_dispatch(tmp_path, no_execd):
    manager, _ = await started(tmp_path)
    try:
        manager.files.root.mkdir(exist_ok=True)
        path = "/workspace/shared.txt"
        before = manager.files.write(path, b"delivered")
        saved = await snapshot(manager)
        after = manager.files.write(path, b"later edit")
        await manager.service({"action": "register", "name": "viewer", "command": "sleep 1"})
        job = str(uuid4())
        with manager.db:
            manager.db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?)",
                               (job, "call", "digest", "{}", "running", "{}", 1))
            manager.db.execute("INSERT INTO environment_jobs VALUES (?,?,?,?,?)",
                               (job, "terminal_exec", "session", manager.container_id, 1))
        manager.prepare_spec(job, {"tty": True, "command": "printf original"}, "terminal_exec")
        state = manager.runtime_root / job / "state"
        (state / "output-0.log").write_bytes(b"original")
        (state / "status.json").write_text(json.dumps({"output_offset": 8}))
        pending = tuple(manager.queue._queue)
        args = (manager, saved["id"], {path: before["version"]})
        with pytest.raises(PermissionError):
            await bind_volume(*args, allowed=lambda _: False)
        first = await bind_volume(*args, allowed=lambda _: True)
        assert first["jobs"]["running"][0]["run_id"] == job
        assert first["files"][path]["current"] == after["version"]
        assert first["files"][path]["snapshot"] == before["version"]
        assert "viewer" in {row["name"] for row in first["services"]}
        manager.finish(job, "failed", {"exit_code": 7, "interrupted": True})
        final = await bind_volume(*args, allowed=lambda _: True)
        item = next(row for row in final["jobs"]["finished"] if row["run_id"] == job)
        assert item["exit_code"] == 7 and item["interrupted"] and item["next_cursor"] == 8
        assert manager.output(job, 3)["output"] == "ginal"
        assert tuple(manager.queue._queue) == pending
        (manager.snapshots.root / (saved["id"] + ".complete")).unlink()
        with pytest.raises(ValueError, match="snapshot_incomplete"):
            await bind_volume(*args, allowed=lambda _: True)
        assert (manager.home / "workspace/shared.txt").read_bytes() == b"later edit"
    finally:
        await manager.close()


async def test_missing_home_is_not_recreated(tmp_path, no_execd):
    manager, _ = await started(tmp_path)
    try:
        manager.home.rename(tmp_path / "detached")
        with pytest.raises(FileNotFoundError):
            await bind_volume(manager, str(uuid4()), {}, allowed=lambda _: True)
        assert not manager.home.exists()
    finally:
        await manager.close()
