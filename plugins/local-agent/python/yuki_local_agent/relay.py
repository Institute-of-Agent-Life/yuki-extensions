"""Event ACK follows a durable local commit. The receiving Work must admit each delivery key once."""
import hashlib
import json

from .wire import without_file_copies


def message(payload):
    """Only public assistant messages, never a nested tool's internal answer."""
    acp = payload.get("acp_message")
    if isinstance(acp, dict) and acp.get("message_id"):
        return acp.get("text")
    item = payload.get("item")
    if isinstance(item, dict) and item.get("type") == "agentMessage":
        return item.get("text", payload.get("text"))
    assistant = payload.get("assistant")
    if isinstance(assistant, dict) and assistant.get("parent_tool_use_id") is None and (
            assistant.get("task_id") is None and payload.get("tool") is None):
        return payload.get("text")
    return None


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


class Relay:
    def __init__(self, delegates):
        self.delegates = delegates
        self.db = delegates.db
        delegates.devices.receive_event = self.accept
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS relay_events (
                device TEXT, id TEXT, digest TEXT, operation TEXT REFERENCES delegates,
                execution TEXT, sequence INTEGER, kind TEXT, public TEXT, speech TEXT, activity TEXT,
                cleared INTEGER DEFAULT 0, PRIMARY KEY(device,id), UNIQUE(device,sequence)
            );
            CREATE INDEX IF NOT EXISTS relay_page ON relay_events(operation,execution,sequence DESC);
            CREATE TABLE IF NOT EXISTS relay_cleared (operation TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS relay_pending (
                delivery TEXT PRIMARY KEY, device TEXT, id TEXT, parent TEXT, status TEXT,
                FOREIGN KEY(device,id) REFERENCES relay_events
            );
        """)

    def accept(self, device, event):
        key, operation, seq = event["event_id"], event["operation_id"], event["sequence"]
        if not key or not operation or type(seq) is not int or seq < 1:
            raise ValueError("invalid_event")
        row = self.delegates.load(operation)
        if row["device"] != device:
            raise PermissionError("device_mismatch")
        digest = hashlib.sha256(encoded(event).encode()).hexdigest()
        ack = {"type": "ack", "event_id": key}
        payload = without_file_copies(event).get("payload", {})
        execution = event.get("execution_id") or operation
        kind = event["kind"]
        if not isinstance(payload, dict) or not isinstance(execution, str) or not isinstance(kind, str):
            raise ValueError("invalid_event")
        speech = message(payload) if kind == "progress" else None
        native = payload.get("native")
        action = native.get("sessionUpdate") if isinstance(native, dict) else None
        with self.db:
            old = self.db.execute("SELECT digest FROM relay_events WHERE device=? AND id=?", (device, key)).fetchone()
            if old:
                if old[0] != digest:
                    raise ValueError("event_conflict")
                return ack
            if self.db.execute("SELECT 1 FROM relay_cleared WHERE operation=?", (operation,)).fetchone():
                return ack
            self.db.execute("""INSERT INTO relay_events
                (device,id,digest,operation,execution,sequence,kind,public,speech,activity)
                VALUES (?,?,?,?,?,?,?,?,?,?)""", (device, key, digest, operation, execution, seq, kind,
                encoded(payload), speech, action or kind))
            if kind in ("completed", "question", "permission", "turn_end"):
                identity = "terminal" if kind in ("completed", "turn_end") else key
                delivery = hashlib.sha256(encoded([device, operation, execution, identity]).encode()).hexdigest()
                self.db.execute("INSERT OR IGNORE INTO relay_pending VALUES(?,?,?,?,'pending')",
                                (delivery, device, key, row["parent"]))
        return ack

    def flush(self, admit):
        """admit atomically checks the Work and current grant, then returns its durable outcome."""
        pending = self.db.execute("""SELECT p.*,e.operation,e.execution,e.kind,e.public FROM relay_pending p
            JOIN relay_events e ON (e.device,e.id)=(p.device,p.id)
            WHERE p.status='pending' ORDER BY e.sequence""").fetchall()
        for item in pending:
            grant_live = True
            try:
                self.delegates.authorize(item["operation"], "watch")
            except PermissionError:
                grant_live = False
            raw = json.loads(item["public"]) if grant_live else {}
            payload = {k: raw[k] for k in ("status", "question_id", "permission_id", "request_id")
                       if k in raw and isinstance(raw[k], str)}
            key = item["delivery"] if grant_live else "revoked:" + item["operation"]
            outcome = admit(key, item["parent"], item["operation"], item["execution"],
                            item["kind"] if grant_live else "revoked", payload)
            if outcome not in ("committed", "already_admitted", "closed", "revoked"):
                continue
            with self.db:
                self.db.execute("UPDATE relay_pending SET status=? WHERE delivery=? AND status='pending'",
                                (outcome, item["delivery"]))

    def page(self, actor, operation, execution, *, cursor=None, limit=25):
        row = self.delegates.load(operation)
        same = self.delegates.devices.authority.same_person
        if not same(actor, row["owner"]):
            if not same(actor, row["actor"]):
                raise PermissionError("not an operation participant")
            self.delegates.authorize(operation, "watch")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("invalid page")
        if cursor is not None and (not isinstance(cursor, list) or len(cursor) != 3
                                   or cursor[:2] != [operation, execution] or type(cursor[2]) is not int):
            raise ValueError("wrong cursor")
        facts = self.db.execute("""SELECT sequence,kind,public,speech,activity FROM relay_events
            WHERE operation=? AND execution=? AND cleared=0 AND (? IS NULL OR sequence<?)
            ORDER BY sequence DESC LIMIT ?""", (operation, execution, cursor and cursor[2], cursor and cursor[2],
                                               limit+1)).fetchall()
        speech = self.db.execute("""SELECT speech FROM relay_events WHERE operation=? AND execution=?
            AND speech IS NOT NULL AND cleared=0 ORDER BY sequence DESC LIMIT 3""", (operation, execution))
        def view(r):
            data = json.loads(r["public"]) if same(actor, row["owner"]) else {"text": r["speech"]}
            return dict(sequence=r["sequence"], kind=r["kind"], activity=r["activity"], payload=data)
        return dict(items=[view(r) for r in facts[:limit]], recent=[r["speech"] for r in speech],
                    next_cursor=[operation, execution, facts[limit-1]["sequence"]] if len(facts)>limit else None)

    def clear(self, operation):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO relay_cleared VALUES(?)", (operation,))
            self.db.execute("""UPDATE relay_pending SET status='closed' WHERE status='pending' AND (device,id)
                             IN (SELECT device,id FROM relay_events WHERE operation=?)""", (operation,))
            self.db.execute("""UPDATE relay_events SET public='{}',speech=NULL,activity=NULL,cleared=1
                             WHERE operation=?""", (operation,))
