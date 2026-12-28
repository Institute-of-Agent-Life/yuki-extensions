"""Reconcile server facts with an existing device ledger, without starting native work."""
import hashlib
import json

from .relay import encoded


def grant_diff(before, after):
    """0179 -> 0180 removes group restrictions. A wider grant requires separate review."""
    def index(rows):
        by_id = {}
        requests = set()
        for row in rows:
            fields = ("id", "instance_id", "owner_person_id", "grantee_person_id", "request_id")
            if not all(isinstance(row[k], str) and row[k] for k in fields):
                raise ValueError("incomplete grant")
            if row["id"] in by_id or row["request_id"] in requests:
                raise ValueError("duplicate grant")
            if bool(row["revoked_at"]) != bool(row["revoke_request_id"]):
                raise ValueError("incomplete revocation")
            requests.add(row["request_id"])
            by_id[row["id"]] = tuple(row[k] for k in (*fields, "revoked_at", "revoke_request_id"))
        return by_id

    old = index(before)
    new = index(after)
    if old != new:
        raise ValueError("grant identity changed")
    for row in before:
        if not row["space_binding_id"] or not isinstance(json.loads(row["scope_json"]), dict):
            raise ValueError("unproven grant scope")
    return {key: "revoked" if facts[-1] else "requires_owner_review" for key, facts in new.items()}


class Handoff:
    def __init__(self, relay):
        self.relay = relay
        self.db = relay.db
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS migrated_grants (
                id TEXT PRIMARY KEY, request TEXT UNIQUE, fingerprint TEXT, disposition TEXT, revocation TEXT
            );
            CREATE TABLE IF NOT EXISTS migrated_operations (
                operation TEXT PRIMARY KEY REFERENCES delegates, issuer TEXT, call_key TEXT,
                execution TEXT, generation INTEGER, relationship TEXT, scope_version INTEGER
            );
        """)

    def grants(self, before, after):
        effects = grant_diff(before, after)
        with self.db:
            for row in after:
                key, request = row["id"], row["request_id"]
                grant = self.db.execute("SELECT * FROM shares WHERE request=?", (request,)).fetchone()
                identity = (row["instance_id"], row["owner_person_id"], row["grantee_person_id"])
                digest = hashlib.sha256(encoded(identity).encode()).hexdigest()
                if grant and tuple(grant)[1:4] != identity:
                    raise ValueError("local grant conflict")
                self.db.execute("INSERT OR IGNORE INTO migrated_grants VALUES(?,?,?,?,?)",
                                (key, request, digest, effects[key], row["revoke_request_id"]))
                prior = self.db.execute("SELECT * FROM migrated_grants WHERE id=?", (key,)).fetchone()
                if not prior or tuple(prior)[1:3] != (request, digest):
                    raise ValueError("grant replay conflict")
                if prior["disposition"] == "revoked":
                    effects[key] = "revoked"
                revoke = row["revoke_request_id"]
                if revoke:
                    if prior["revocation"] not in (None, revoke) or (grant and grant["revoked"] not in (None, revoke)):
                        raise ValueError("revocation conflict")
                    self.db.execute("UPDATE shares SET revoked=? WHERE request=?", (revoke, request))
                    self.db.execute("UPDATE migrated_grants SET disposition='revoked', revocation=? WHERE id=?", (revoke, key))
                elif grant and not grant["revoked"]:
                    raise ValueError("active grant requires separate owner review")
        return effects

    def register(self, operation, *, execution, generation, relationship, scope_version, cancelled=False):
        key = operation["id"]
        live = self.relay.delegates.load(key)
        if (live["device"], live["instance"]) != (operation["device_id"], operation["instance_id"]):
            raise ValueError("operation target changed")
        if not execution or type(generation) is not int or generation < 1 or type(cancelled) is not bool:
            raise ValueError("missing execution identity")
        if relationship not in ("observe", "new", "takeover") or type(scope_version) is not int or scope_version < 1:
            raise ValueError("unproven scope")
        facts = (key, operation.get("issuer_work_id"), operation.get("host_call_key"),
                 execution, generation, relationship, scope_version)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO migrated_operations VALUES(?,?,?,?,?,?,?)", facts)
            row = self.db.execute("SELECT * FROM migrated_operations WHERE operation=?", (key,)).fetchone()
            if tuple(row) != facts:
                raise ValueError("operation replay conflict")
            if cancelled:
                self.db.execute("UPDATE delegates SET cancelled=1 WHERE operation=?", (key,))

    def event(self, record, *, generation, sequence):
        key, device = record["operation_id"], record["device_id"]
        op = self.db.execute("SELECT * FROM migrated_operations WHERE operation=?", (key,)).fetchone()
        if not op or type(generation) is not int or generation != op["generation"]:
            raise ValueError("stale operation")
        payload = json.loads(record["payload_json"])
        if not isinstance(payload, dict):
            raise ValueError("invalid payload")
        public = {k: v for k, v in payload.items() if isinstance(v, str)
                  and k in ("status", "question_id", "permission_id", "request_id")}
        return self.relay.accept(device, dict(type="event", event_id=record["event_id"],
                                 operation_id=key, execution_id=op["execution"], sequence=sequence,
                                 kind=record["kind"], payload=public))

    def contiguous(self, device):
        cursor = 0
        for seq, in self.db.execute("SELECT sequence FROM relay_events WHERE device=? ORDER BY sequence", (device,)):
            if seq != cursor + 1:
                break
            cursor = seq
        return cursor
