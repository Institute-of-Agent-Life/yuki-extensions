"""Client share operations over the existing device, inbox and delegation ledgers.

The Host resolves authenticated people, including merges. Selection suggestions
never grant or deny access. Only Connector receipts may confirm cancellation.
"""
from datetime import UTC, datetime

from .computer import ComputerAccess


class ShareService:
    def __init__(self, delegates, resolve_enabled, candidates):
        self.delegates = delegates
        self.devices = delegates.devices
        self.db = delegates.db
        self.computers = ComputerAccess(self.devices)
        self.resolve = resolve_enabled
        self.candidates = candidates
        self.db.execute("""CREATE TABLE IF NOT EXISTS published_labels(
            request TEXT PRIMARY KEY, kind TEXT NOT NULL, label TEXT NOT NULL, created TEXT NOT NULL)""")

    def _person(self, actor):
        person = self.resolve(actor)
        if not person:
            raise PermissionError("person_disabled")
        return person

    def publish(self, actor, body):
        owner, person = self._person(actor), self._person(body["grantee_person_id"])
        key, label = body["request_id"], body["label"].strip()
        if owner == person or not key or not 1 <= len(label) <= 128:
            raise ValueError("invalid_share")
        computer = "device_id" in body
        if computer == ("instance_id" in body) or (computer and body.get("access") != "receive_files"):
            raise ValueError("invalid_scope")
        kind = "computer" if computer else "agent"
        # The underlying insert commits both rows on this connection. A rejected
        # permission, conflicting identity or changed label rolls back the label.
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO published_labels VALUES(?,?,?,?)",
                            (key, kind, label, datetime.now(UTC).isoformat()))
            prior = self.db.execute("SELECT kind,label FROM published_labels WHERE request=?", (key,)).fetchone()
            if tuple(prior) != (kind, label):
                raise ValueError("share_conflict")
            if computer:
                self.computers.share(owner, body["device_id"], person, key)
            else:
                self.devices.share(owner, body["instance_id"], person, "prompt", key)
        return self._view(owner, key)

    def _view(self, actor, key):
        item = self.db.execute("""SELECT l.*, COALESCE(s.owner,c.owner) owner,
                       COALESCE(s.person,c.grantee) grantee, COALESCE(s.revoked,c.revoked) revoked,
                       s.instance, i.driver, i.local, COALESCE(i.device,c.device) device
                FROM published_labels l
                LEFT JOIN shares s ON l.kind='agent' AND s.request=l.request
                LEFT JOIN instances i ON s.instance=i.id
                LEFT JOIN inbox_shares c ON l.kind='computer' AND c.id=l.request
                WHERE l.request=?""", (key,)).fetchone()
        if not item:
            return None
        owner = self.devices.authority.same_person(actor, item["owner"])
        if not owner and not self.devices.authority.same_person(actor, item["grantee"]):
            return None
        state = "active"
        if item["revoked"]:
            state = "revoked"
        else:
            try:
                self.devices.binding(item["device"])
            except PermissionError:
                state = "device_revoked"
            else:
                sessions = self.devices.connections
                if item["instance"] and sessions.online(item["device"]) and (
                        item["local"] not in sessions.get(item["device"]).instances):
                    state = "instance_removed"
        view = dict(id=key, label=item["label"], state=state, created_at=item["created"])
        if item["kind"] == "agent":
            view["driver"] = item["driver"]
        else:
            view["access"] = "receive_files"
        if owner:
            view["grantee"] = {"person_id": item["grantee"]}
            if item["instance"]:
                view["instance_id"] = item["instance"]
            else:
                view["device"] = item["device"]
        else:
            view["provider"] = {"person_id": item["owner"]}
        return view

    def overview(self, actor, *, computer=False):
        actor = self._person(actor)
        kind = "computer" if computer else "agent"
        result = dict(published=[], received=[], candidates=self.candidates(actor))
        catalog = self.devices.catalog(actor)
        owned = {d["id"] for d in catalog["devices"]
                 if self.devices.authority.same_person(actor, self.devices.binding(d["id"]).owner)}
        if computer:
            result["computers"] = [d for d in catalog["devices"] if d["id"] in owned]
        else:
            result["instances"] = [i for i in catalog["instances"] if i["device_id"] in owned]
        for row in self.db.execute("SELECT request FROM published_labels WHERE kind=? ORDER BY created", (kind,)):
            item = self._view(actor, row[0])
            if item:
                result["published" if "grantee" in item else "received"].append(item)
        return result

    def revoke(self, actor, identity, request_id):
        actor = self._person(actor)
        view = self._view(actor, identity)
        if not view or "grantee" not in view:
            raise PermissionError("owner_required")
        if "device" in view:
            self.computers.revoke(actor, identity, request_id)
        else:
            self.devices.unshare(actor, identity, request_id)
        return self._view(actor, identity)

    def stop(self, actor, identity, operation):
        row = self.delegates.load(operation)
        if row["grant_key"] != identity or not self.devices.authority.same_person(
                self._person(actor), row["owner"]):
            raise PermissionError("owner_required")
        if row["stopped"]:
            return "confirmed"
        self.delegates.cancel(operation)
        return "requested"

    def requests(self, actor):
        return [q for q in self.delegates.waiting(self._person(actor)) if q["kind"] == "permission"]

    def answer(self, actor, permission_id, request_id):
        actor = self._person(actor)
        rows = self.db.execute("""SELECT operation FROM questions
            WHERE id=? AND recipient=? AND kind='permission'""", (permission_id, actor)).fetchall()
        if len(rows) != 1:
            raise PermissionError("unknown_permission")
        return self.delegates.answer(actor, rows[0][0], permission_id, request_id)
