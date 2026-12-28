"""Read historical references from one explicitly supplied, closed plugin snapshot."""
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import sqlite3


@dataclass(frozen=True)
class Approval:
    version: str
    api: str
    manifest: str
    permissions: frozenset[str]


def inspect_namespace(snapshot: Path, plugin: str, *, current, session_allowed, forgotten=()):
    """The Host supplies live package authority and explicit per-session access.
    Old permissions are never imported. No private contents or executable payloads leave this reader.
    """
    result = dict(status="quarantined", sessions=[], operations=[], storage=[], config=[], dispatch=False)
    if plugin.casefold() in {"code", "tavily"}:
        return dict(result, status="retired")
    approval = current(plugin)
    if approval is None:
        return dict(result, status="reader_pending")
    if not approval.permissions:
        return result
    if snapshot.is_symlink() or not snapshot.is_file() or any(
            Path(str(snapshot) + suffix).exists() for suffix in ("-journal", "-wal", "-shm")):
        raise ValueError("closed snapshot required")
    with closing(sqlite3.connect(snapshot.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        rows = db.execute("""SELECT version,plugin_api,manifest_hash FROM plugin_installations
                             WHERE plugin_id=?""", (plugin,)).fetchall()
        if rows != [(approval.version, approval.api, approval.manifest)]:
            return result
        if "storage.private" in approval.permissions:
            result["storage"] = db.execute("""SELECT plugin_id,namespace,key,version FROM plugin_state
                    WHERE plugin_id=? ORDER BY namespace,key""", (plugin,)).fetchall()
            result["config"] = db.execute("""SELECT id,key,version FROM plugin_config_values
                    WHERE plugin_id=? ORDER BY id""", (plugin,)).fetchall()
        if "agent.session" in approval.permissions:
            for sid, person, space, next_sequence in db.execute("""
                    SELECT session_id,canonical_owner_person_id,canonical_space_id,next_sequence
                    FROM plugin_agent_sessions WHERE plugin_id=? AND status='active' ORDER BY session_id""", (plugin,)):
                if sid in forgotten or not session_allowed(person, space):
                    continue
                messages = db.execute("""SELECT id,sequence,role FROM plugin_agent_messages
                    WHERE session_id=? ORDER BY sequence""", (sid,)).fetchall()
                if next_sequence != len(messages) + 1 or any(
                        n != sequence for n, (_, sequence, _) in enumerate(messages, 1)):
                    raise ValueError("session_sequence_gap")
                result["sessions"].append(dict(key=(plugin, sid), messages=messages))
        result["operations"] = db.execute("""SELECT notification_id,part_key FROM plugin_notification_outbox
                WHERE plugin_id=? ORDER BY notification_id,part_key""", (plugin,)).fetchall()
    if current(plugin) != approval:
        raise PermissionError("approval_changed")
    return dict(result, status="history_only")
