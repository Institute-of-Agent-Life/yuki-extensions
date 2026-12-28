"""Server-side import of public entry facts only. No outbox, credentials or installer."""
import hashlib
import json


def identifier(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing entry key")
    return value


class EntryHistory:
    def __init__(self, db):
        self.db = db
        db.executescript("""
            CREATE TABLE IF NOT EXISTS entry_devices(
                device TEXT PRIMARY KEY, person TEXT NOT NULL, installation TEXT NOT NULL,
                purpose TEXT NOT NULL, revoked TEXT
            );
            CREATE TABLE IF NOT EXISTS entry_history(
                device TEXT, thread TEXT, category TEXT, request TEXT, facts TEXT NOT NULL,
                PRIMARY KEY(device,thread,category,request),
                FOREIGN KEY(device) REFERENCES entry_devices(device)
            );
        """)

    def import_rows(self, devices, rows):
        count = 0
        with self.db:
            for row in devices:
                key = identifier(row["id"])
                values = tuple(identifier(row[k]) for k in ("person_id", "installation", "purpose"))
                revoked = row["revoked_at"]
                if revoked is not None:
                    identifier(revoked)
                self.db.execute("INSERT OR IGNORE INTO entry_devices VALUES(?,?,?,?,?)", (key, *values, revoked))
                current = self.db.execute("SELECT * FROM entry_devices WHERE device=?", (key,)).fetchone()
                if tuple(current)[1:4] != values or (revoked and current[4] not in (None, revoked)):
                    raise ValueError("device history conflict")
                if revoked:
                    self.db.execute("UPDATE entry_devices SET revoked=? WHERE device=?", (revoked, key))
            for row in rows:
                device = identifier(row["device_id"])
                self.check_binding(device, row["person_id"], row["installation"])
                category = row["category"]
                fields = {
                    "input": ("prompt_id", "disposition", "event_id"),
                    "move": ("receipt_id", "position"),
                    "cursor": ("position",),
                    "update": ("operation_id", "target", "status"),
                    "grant": ("owner_person_id", "grantee_person_id", "access", "revoked_at", "revoke_request_id"),
                    "cancel": ("event_id", "affected_json", "withdrawn"),
                }
                if category not in fields:
                    raise ValueError("unknown entry record")
                facts = {k: row[k] for k in fields[category]}
                if category == "update":
                    target = facts.pop("target")
                    if not isinstance(target, dict) or not all(
                            isinstance(k, str) and (v is None or isinstance(v, str)) for k, v in target.items()):
                        raise ValueError("invalid update target")
                    facts["target_sha256"] = hashlib.sha256(json.dumps(target, sort_keys=True).encode()).hexdigest()
                if category == "grant":
                    if (row["owner_person_id"] != row["person_id"] or
                            bool(row["revoked_at"]) != bool(row["revoke_request_id"])):
                        raise ValueError("invalid device grant")
                    identifier(row["grantee_person_id"])
                if category == "cancel":
                    if not isinstance(json.loads(row["affected_json"]), list) or type(row["withdrawn"]) is not bool:
                        raise ValueError("invalid cancellation")
                if any(type(v) not in (str, int, bool) and not (category == "grant" and
                       k in ("revoked_at", "revoke_request_id") and v is None) for k, v in facts.items()):
                    raise ValueError("non-scalar entry fact")
                key = (device, identifier(row["thread"]), category, identifier(row["request_id"]))
                data = json.dumps(facts, sort_keys=True)
                count += self.db.execute("INSERT OR IGNORE INTO entry_history VALUES(?,?,?,?,?)", (*key, data)).rowcount
                if self._find(key) != facts:
                    raise ValueError("inconsistent entry receipt")
        return count

    def check_binding(self, device, person, installation):
        row = self.db.execute("SELECT person, installation FROM entry_devices WHERE device=?", (device,)).fetchone()
        if not row or tuple(row) != (person, installation):
            raise PermissionError("different entry owner or installation")

    def _find(self, key):
        found = self.db.execute("""SELECT facts FROM entry_history
            WHERE device=? AND thread=? AND category=? AND request=?""", key).fetchone()
        return json.loads(found[0]) if found else None

    def receipt(self, person, installation, device, thread, category, request):
        self.check_binding(device, person, installation)
        return self._find((device, thread, category, request))
