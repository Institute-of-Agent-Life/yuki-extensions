"""Bind existing Manager state in place. Never create, restore or submit work."""
from collections.abc import Callable
import hashlib
import json
import os

from yuki.sandbox.manager import TERMINAL, identifier
from yuki.sandbox.persistent import PersistentManager
from yuki.workspace.files import FileWorkspace


def _version(files: FileWorkspace, path: str) -> str:
    with files.open_file(path) as fd:
        digest = hashlib.sha256()
        while chunk := os.read(fd, 65536):
            digest.update(chunk)
        return digest.hexdigest()


async def bind_volume(manager: PersistentManager, snapshot_id: str, deliveries: dict[str, str],
                      *, allowed: Callable[[str], bool]) -> dict:
    """The Host checks forget/retention policy before granting access to a snapshot."""
    snapshot_id = identifier(snapshot_id)
    if not allowed(snapshot_id):
        raise PermissionError("snapshot_revoked")
    for volume in (manager.home, manager.files.root, manager.runtime_root, manager.snapshots.root):
        os.close(FileWorkspace(volume).root_fd())
    if not (manager.root / "jobs.sqlite3").is_file():
        raise FileNotFoundError("manager_database_missing")
    snapshots = manager.snapshots
    if snapshots.busy():
        raise ValueError("snapshot_busy")
    ready = {row["id"]: row for row in snapshots.ready()}
    if snapshot_id not in ready or not snapshots.complete(snapshot_id):
        raise ValueError("snapshot_incomplete")
    selected = ready[snapshot_id]
    generation = manager.container_id
    code, _ = await manager.command("docker", "image", "inspect", selected["image"])
    if code:
        raise ValueError("snapshot_image_missing")
    if not allowed(snapshot_id):
        raise PermissionError("snapshot_revoked")
    if (generation != manager.container_id or snapshots.busy() or not snapshots.complete(snapshot_id)
            or snapshot_id not in {row["id"] for row in snapshots.ready()}):
        raise ValueError("snapshot_changed")
    previous = FileWorkspace(snapshots.root / snapshot_id / "workspace")
    files = {}
    for path, expected in deliveries.items():
        original = _version(previous, path)
        if original != expected:
            raise ValueError("delivery_version_conflict")
        try:
            current = _version(manager.files, path)
        except FileNotFoundError:
            current = None
        files[path] = {"snapshot": original, "current": current}
    jobs = {"finished": [], "running": [], "unknown": []}
    for row in manager.db.execute("""
        SELECT j.id,j.request_id,j.state,j.result,e.container_id,e.dispatched
        FROM jobs j LEFT JOIN environment_jobs e ON e.id=j.id ORDER BY j.created
    """):
        result = json.loads(row["result"])
        group = "unknown"
        if row["state"] in TERMINAL and not result.get("uncertain"):
            group = "finished"
        elif row["state"] == "running" and row["dispatched"] and generation and row["container_id"] == generation:
            group = "running"
        page = manager.output(row["id"])
        jobs[group].append(dict(run_id=row["id"], request_id=row["request_id"], state=row["state"],
                                interrupted=bool(result.get("interrupted")), exit_code=result.get("exit_code"),
                                next_cursor=page["next_cursor"], output_lost=page["output_lost"]))
    services = [dict(row) for row in manager.db.execute(
        "SELECT name,enabled,run_id,attempts FROM environment_services ORDER BY name")]
    return dict(generation=generation, configured_profile=manager.profile, configured_image=manager.image,
                observed_mode=manager.desktop_manifest.get("browser_mode"), tools=manager.desktop_manifest["tools"],
                snapshot_id=snapshot_id, snapshot_image=selected["image"], snapshot_generation=selected["container_id"],
                jobs=jobs, files=files, services=services)
