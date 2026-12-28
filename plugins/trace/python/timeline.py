"""Short-lived projection of authorized trace.read pages. The Host remains the effect ledger."""
from collections import deque
from datetime import datetime, timedelta, timezone
import gzip
import json
import re
import sqlite3


FIELDS = ("id", "source_event_id", "conversation_id", "turn_id", "work_id", "operation_id",
          "generation", "kind", "origin", "state", "request_kind", "chain", "physical_attempt",
          "quota_class", "preferred_model", "actual_model", "tool", "part_index", "cost_micros")
NUMERIC = {"id", "source_event_id", "generation", "part_index", "cost_micros"}
COUNTS = ("input_tokens", "output_tokens", "duration_ms", "added_lines", "removed_lines", "output_bytes")
KEYS = {"turn": "turn_id", "work": "work_id", "event": "source_event_id"}


def timestamp(text):
    value = datetime.fromisoformat(text)
    if value.tzinfo is None:
        raise ValueError("unqualified timestamp")
    return value.astimezone(timezone.utc)


def project(item, days):
    """Only structured Host metadata and numeric summaries cross the projection boundary."""
    record = {}
    for key in FIELDS:
        value = item.get(key)
        if value is None:
            continue
        if key in NUMERIC:
            if type(value) is not int or value < 0:
                raise ValueError("invalid numeric metadata")
        elif not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,128}", value):
            raise ValueError("invalid metadata identifier")
        record[key] = value
    if not {"id", "source_event_id", "conversation_id", "kind", "turn_id"} <= record.keys():
        raise ValueError("missing trace identity")
    created = timestamp(item["created_at"])
    expires = created + timedelta(days=days)
    if item.get("expires_at"):
        expires = min(expires, timestamp(item["expires_at"]))
    record.update(created_at=created.isoformat(), expires_at=expires.isoformat())
    summary = item.get("metrics", {})
    record["metrics"] = {k: summary[k] for k in COUNTS if type(summary.get(k)) is int and summary[k] >= 0}
    return record


class Timeline:
    def __init__(self, path, *, authorized, retention_days=14, capacity=256):
        if type(retention_days) is not int or retention_days < 1 or type(capacity) is not int or capacity < 1:
            raise ValueError("invalid trace limits")
        self.days, self.authorized, self.capacity = retention_days, authorized, capacity
        self.pending, self.dropped = deque(), 0
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS trace (
                id INTEGER PRIMARY KEY, source INTEGER NOT NULL, expires TEXT NOT NULL, record TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS expiry ON trace(expires);
            CREATE INDEX IF NOT EXISTS source_event ON trace(source);
            CREATE TABLE IF NOT EXISTS forgotten (source INTEGER PRIMARY KEY);
        """)

    def queue(self, item):
        if len(self.pending) >= self.capacity:
            self.dropped += 1
            return False
        self.pending.append(project(item, self.days))
        return True

    def store(self, row, now):
        if timestamp(row["expires_at"]) <= now:
            return "expired"
        source = row["source_event_id"]
        if self.db.execute("SELECT 1 FROM forgotten WHERE source=?", (source,)).fetchone():
            return "forgotten"
        if not self.authorized(row, "metadata"):
            return "revoked"
        body = json.dumps(row, sort_keys=True, separators=(",", ":"))
        prior = self.db.execute("SELECT record FROM trace WHERE id=?", (row["id"],)).fetchone()
        if prior:
            if body != prior[0]:
                raise ValueError("changed trace identity")
            return "duplicate"
        cursor = self.db.execute("""INSERT INTO trace SELECT ?,?,?,?
            WHERE NOT EXISTS (SELECT 1 FROM forgotten WHERE source=?)""",
            (row["id"], source, row["expires_at"], body, source))
        return "retained" if cursor.rowcount else "forgotten"

    def drain(self, now):
        pending = list(self.pending)
        with self.db:
            results = [self.store(row, now) for row in pending]
        for _ in pending:
            self.pending.popleft()
        return results

    def forget(self, source):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO forgotten VALUES (?)", (source,))
            self.db.execute("DELETE FROM trace WHERE source=?", (source,))

    def cleanup(self, now):
        with self.db:
            return self.db.execute("DELETE FROM trace WHERE expires<=?", (now.astimezone(timezone.utc).isoformat(),)).rowcount

    def page(self, kind, identity, *, now, after=0, limit=20, content=False):
        if (kind not in KEYS or type(limit) is not int or not 1 <= limit <= 20 or type(after) is not int
                or after < 0 or type(content) is not bool or not identity):
            raise ValueError("invalid trace page")
        self.cleanup(now)
        page = []
        for (record,) in self.db.execute("SELECT record FROM trace WHERE id>? ORDER BY id", (after,)):
            row = json.loads(record)
            if str(row.get(KEYS[kind], "")) != str(identity) or not self.authorized(row, "metadata"):
                continue
            if not content:
                row.pop("metrics")
            elif not self.authorized(row, "content"):
                raise PermissionError("trace content unavailable")
            page.append(row)
            if len(page) == limit:
                break
        return page

    def export(self, *args, **kw):
        rows = self.page(*args, **kw)
        return gzip.compress(json.dumps({"schema": "yuki.trace.summary/1", "items": rows}).encode(), mtime=0)
