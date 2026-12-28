"""Durable approvals for native delegations. Commands are dispatched only by the bound Host."""
import json
from pathlib import PurePosixPath

FULL_ACCESS = {"write_paths": ["/"], "network": True, "commands": ["*"]}


def scope_for(original, requested, *, narrow):
    if requested is None:
        return original
    if not isinstance(requested, dict) or requested.keys() - FULL_ACCESS.keys():
        raise ValueError("invalid_scope")
    result = {**original, **requested} if narrow else {
        "commands": [], "network": False, "write_paths": [], **requested}
    for key in ("commands", "write_paths"):
        if not isinstance(result[key], list) or not all(isinstance(v, str) and v.strip() for v in result[key]):
            raise ValueError("invalid_scope")
    if type(result["network"]) is not bool:
        raise ValueError("invalid_scope")
    roots = [PurePosixPath(path) for path in original["write_paths"]]
    for raw in result["write_paths"]:
        path = PurePosixPath(raw)
        if not path.is_absolute() or ".." in path.parts or "\\" in raw or "\0" in raw:
            raise ValueError("invalid_scope")
        if narrow and not any(path == root or root in path.parents for root in roots):
            raise PermissionError("session_scope_exceeds")
    if narrow and ((result["network"] and not original["network"]) or
                   ("*" not in original["commands"] and set(result["commands"]) - set(original["commands"]))):
        raise PermissionError("session_scope_exceeds")
    return result


def select(executor, *, device, relationship, session, shared, previous, capabilities):
    if not isinstance(executor, dict) or not isinstance(executor.get("agent"), str) or not executor["agent"]:
        raise ValueError("executor_required")
    if executor.get("device", device) != device:
        raise ValueError("device_mismatch")
    if relationship not in ("new", "takeover", "observe") or (relationship == "new") != (session is None):
        raise ValueError("session_mismatch")
    selected = {"device": device, "agent": executor["agent"], "relationship": relationship}
    if relationship == "observe":
        if shared or {"model", "model_scope", "scope"}.intersection(executor):
            raise PermissionError("observe_owner_only")
        return selected
    if "model" in executor or "model_scope" in executor:
        model = executor.get("model")
        scope = executor.get("model_scope", "main")
        if not isinstance(model, str) or not model.strip() or scope not in ("main", "all"):
            raise ValueError("invalid_model_selection")
        if ("model" if scope == "main" else "model_all") not in capabilities:
            raise PermissionError("model_scope_unsupported")
        selected.update(model=model, model_scope=scope)
    selected["scope"] = scope_for(previous if previous is not None else FULL_ACCESS, executor.get("scope"),
                                   narrow=shared and session is not None)
    if selected["scope"] != FULL_ACCESS and "scope" not in capabilities:
        raise PermissionError("scope_unsupported")
    return selected


class Delegations:
    def __init__(self, devices):
        self.devices = devices
        self.db = devices.db
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS delegates(
                operation TEXT PRIMARY KEY, parent TEXT, device TEXT, instance TEXT, owner TEXT, actor TEXT,
                grant_key TEXT, requested_session TEXT, executor TEXT, session TEXT, accepted INTEGER, model TEXT, observed TEXT,
                cancelled INTEGER DEFAULT 0, stopped INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS questions(
                operation TEXT REFERENCES delegates, id TEXT, kind TEXT, recipient TEXT, summary TEXT,
                answer_key TEXT UNIQUE, PRIMARY KEY(operation,id)
            );
            CREATE INDEX IF NOT EXISTS waiting_by_recipient ON questions(recipient,answer_key);
        """)

    def load(self, operation):
        row = self.db.execute("SELECT * FROM delegates WHERE operation=?", (operation,)).fetchone()
        if row is None:
            raise KeyError(operation)
        return row

    def latest(self, instance, session):
        if session is None:
            return None
        row = self.db.execute("""SELECT executor FROM delegates WHERE instance=? AND session=?
                              AND accepted=1 AND json_type(executor,'$.scope')='object'
                              ORDER BY rowid DESC LIMIT 1""", (instance, session)).fetchone()
        return json.loads(row["executor"])["scope"] if row else None

    def begin(self, operation, parent, actor, executor, *, session=None, relationship="new", grant_key=None):
        if not isinstance(executor, dict) or not isinstance(executor.get("agent"), str):
            raise ValueError("executor_required")
        instance = executor.get("agent")
        item = self.db.execute("SELECT * FROM instances WHERE id=?", (instance,)).fetchone()
        if not item or not operation or not parent:
            raise ValueError("invalid_delegation")
        device = item["device"]
        owner = self.devices.binding(device).owner
        shared = not self.devices.authority.same_person(actor, owner)
        if shared:
            self.require_grant(grant_key, actor, instance)
        if session is not None and (not isinstance(session, str) or not session):
            raise ValueError("invalid_session")
        if session is not None and not self.devices.authority.session_visible(actor, instance, session):
            raise PermissionError("unknown_session")
        connection = self.devices.connections.get(device)
        if item["local"] not in connection.instances:
            raise PermissionError("instance_offline")
        selected = select(executor, device=device, relationship=relationship, session=session,
                          shared=shared, previous=self.latest(instance, session),
                          capabilities=connection.declared[item["local"]])
        values = (operation, parent, device, instance, owner, actor, grant_key, session,
                  json.dumps(selected, sort_keys=True))
        with self.db:
            self.db.execute("""INSERT OR IGNORE INTO delegates
                (operation,parent,device,instance,owner,actor,grant_key,requested_session,executor,session)
                VALUES(?,?,?,?,?,?,?,?,?,?)""", (*values, session))
            if tuple(self.load(operation))[:9] != values:
                raise ValueError("operation_conflict")
        return selected

    def require_grant(self, key, actor, instance):
        grant = self.db.execute("""SELECT person FROM shares WHERE request=? AND instance=?
                                AND action='prompt' AND revoked IS NULL""", (key, instance)).fetchone()
        if not grant or not self.devices.authority.same_person(actor, grant[0]):
            raise PermissionError("no_current_grant")

    def authorize(self, operation, action):
        row = self.load(operation)
        executor = json.loads(row["executor"])
        if executor["relationship"] == "observe" and action not in ("watch", "detach"):
            raise PermissionError("observe_only")
        self.devices.binding(row["device"])
        if row["cancelled"] and action != "cancel":
            raise PermissionError("cancelled")
        if not self.devices.authority.same_person(row["actor"], row["owner"]):
            self.require_grant(row["grant_key"], row["actor"], row["instance"])
        return executor

    def record(self, operation, *, session, accepted, model=None, observed=None):
        row = self.load(operation)
        if type(accepted) is not bool or row["session"] not in (None, session) or not session:
            raise ValueError("invalid_receipt")
        if row["accepted"] is not None and (row["accepted"], row["model"], row["observed"]) != (
                accepted, model, observed):
            raise ValueError("receipt_conflict")
        with self.db:
            self.db.execute("UPDATE delegates SET accepted=?, session=?, model=?, observed=? WHERE operation=?",
                            (accepted, session, model, observed, operation))

    def ask(self, operation, key, kind, summary):
        if not key or kind not in ("permission", "question"):
            raise ValueError("invalid_question")
        row = self.load(operation)
        recipient = row["owner" if kind == "permission" else "actor"]
        values = operation, key, kind, recipient, summary[:200]
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO questions VALUES(?,?,?,?,?,NULL)", values)
            item = self.db.execute("SELECT * FROM questions WHERE operation=? AND id=?", (operation, key)).fetchone()
            if tuple(item)[:5] != values:
                raise ValueError("question_conflict")

    def waiting(self, person):
        return [dict(row) for row in self.db.execute(
            "SELECT operation,id,kind,summary FROM questions WHERE recipient=? AND answer_key IS NULL ORDER BY rowid",
            (person,))]

    def answer(self, person, operation, key, answer_key):
        self.authorize(operation, "respond")
        with self.db:
            changed = self.db.execute("""UPDATE questions SET answer_key=? WHERE operation=? AND id=?
                                      AND recipient=? AND (answer_key IS NULL OR answer_key=?)""",
                                      (answer_key, operation, key, person, answer_key))
            if not answer_key or changed.rowcount != 1:
                raise PermissionError("wrong_recipient_or_answered")
            return self.db.execute("SELECT count(*) FROM questions WHERE operation=? AND answer_key IS NULL",
                                   (operation,)).fetchone()[0]

    def cancel(self, operation, *, confirmed=False):
        self.authorize(operation, "cancel")
        with self.db:
            self.db.execute("UPDATE delegates SET cancelled=1, stopped=max(stopped,?) WHERE operation=?",
                            (int(confirmed), operation))
