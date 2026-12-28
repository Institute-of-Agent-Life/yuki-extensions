"""Replay the alpha trace export through the scope and retention boundary."""
from datetime import datetime, timezone, timedelta
import gzip
import os
import sys
import tempfile


def run(root, output):
    if not __debug__:
        raise RuntimeError("requires assertions")
    sys.path[:0] = [str(root / "ci/v4"), str(root / "plugins/trace/python")]
    from case_kit import held_slot
    from timeline import Timeline
    from trace_import import import_page

    held_slot(root, "EXT-057")
    now = datetime(2026, 11, 1, tzinfo=timezone.utc)
    item = dict(id=1, source_event_id=1, turn_id="one", kind="tool", conversation_id="c",
                created_at=(now - timedelta(days=15)).isoformat(),
                expires_at=(now + timedelta(days=5)).isoformat(),
                payload={"arguments": "canary", "full_edit": "canary", "token": "canary"})
    exported = {"schema": "yuki.trace.export/1", "page": {"items": [
        item, dict(item, id=2, source_event_id=2, expires_at=now.isoformat()),
        dict(item, id=3, source_event_id=3), dict(item, id=4, source_event_id=4, conversation_id="d")]}}
    with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as path:
        trace = Timeline(path + "/trace.db", authorized=lambda row, right: row["conversation_id"] == "c",
                         retention_days=30)
        trace.forget(3)
        result = import_page(trace, exported, now)
        assert result == dict(retained=1, revoked=1, expired=1, forgotten=1, cleared=0, effect="unknown")
        assert import_page(trace, exported, now)["duplicate"] == 1
        assert import_page(trace, None, now)["effect"] == "unknown"
        assert b"canary" not in gzip.decompress(trace.export("turn", "one", content=True, now=now))
        assert trace.cleanup(now + timedelta(days=5)) == 1
        assert not trace.page("turn", "one", now=now + timedelta(days=6))
        trace.db.close()
    return "trace-import.json", result
