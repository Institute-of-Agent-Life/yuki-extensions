"""Private management adapter. Request context and effects belong to the trusted Host."""
import hashlib
import json
import sqlite3
import subprocess
import uuid
from contextlib import closing, contextmanager
from pathlib import Path


def encode(item):
    return json.dumps(item, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def fingerprint(item):
    return hashlib.sha256(encode(item).encode()).hexdigest()


class Management:
    def __init__(self, binary, directory, host):
        self.binary = Path(binary).resolve(strict=True)
        self.host = host
        self.path = Path(directory) / "control.sqlite3"
        self.catalog = json.loads((Path(__file__).parents[1] / "inputs/management.json").read_bytes())
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS confirmations(
                    id TEXT PRIMARY KEY, binding TEXT UNIQUE NOT NULL, expires INTEGER NOT NULL,
                    consumed INTEGER);
                CREATE TABLE IF NOT EXISTS effects(
                    binding TEXT PRIMARY KEY, operation TEXT UNIQUE NOT NULL, receipt TEXT);
            """)

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def registered(self, command):
        canonical = self.catalog["aliases"].get(command, command)
        if canonical not in self.catalog["commands"]:
            raise ValueError("unknown management command")
        return canonical

    def authorize(self, session, command, args):
        name = self.registered(command)
        ctx = self.host.principal(session)
        if ctx.get("revoked"):
            raise PermissionError("inactive principal")
        personal = name.startswith(("/ai memory ", "/ai preference ", "/ai automation "))
        if personal and {"user", "person", "person_id", "target", "owner"} & args.keys():
            raise PermissionError("personal scope is implicit")
        if name.startswith("/ai admin config ") and "key" in args:
            key = args["key"].strip().casefold()
            spec = next((v for k, v in self.catalog["config"].items()
                         if key in [k.casefold(), *(s.casefold() for s in v["aliases"])]), None)
            if not spec or spec["sensitive"] and "value" in args:
                raise ValueError("unavailable or protected key")
        if any(k in args for k in ("token", "password", "api_key", "secret", "authorization")):
            raise ValueError("use original private message references")
        query = {k: ctx[k] for k in ("actor", "operator", "entry", "work", "generation", "private", "original", "revision")}
        query.update(command=name, target=args.get("target", ctx["actor"]), payload_hash=fingerprint(args))
        if name.startswith("/ai admin config "):
            query.update(config=args.get("key"), scope=args.get("scope"), value=args.get("value"))
        checked = subprocess.run([self.binary, "authority"], input=encode(query).encode(),
                                 capture_output=True, timeout=8)
        if checked.returncode:
            raise PermissionError("operation refused")
        return json.loads(checked.stdout), ctx

    def execute(self, session, command, args, operation, confirmation=None):
        operation = str(uuid.UUID(operation))
        args = json.loads(encode(args))
        decision, ctx = self.authorize(session, command, args)
        name, binding = decision["command"], decision["binding"]
        if decision["config"]:
            args["key"] = decision["config"]["key"]
        if not decision["changes"]:
            return self.host.read(ctx, name, args)
        # The Host verifies original evidence on every use and consumes the action
        # under its own user, revision, entry and work checks. No raw message is stored.
        self.host.require_source(ctx, args)
        with self.transaction() as db:
            old = db.execute("SELECT binding,receipt FROM effects WHERE operation=?", (operation,)).fetchone()
            if old:
                if binding != old[0]:
                    raise ValueError("operation_conflict")
                return json.loads(old[1]) if old[1] else {"status": "unknown", "operation": operation}
            if decision["confirmation"]:
                if confirmation is None:
                    impact = self.host.preview(ctx, name, args)
                    db.execute("INSERT OR IGNORE INTO confirmations VALUES(?,?,unixepoch()+600,NULL)",
                               (str(uuid.uuid4()), binding))
                    row = db.execute("SELECT id FROM confirmations WHERE binding=? AND consumed IS NULL AND expires>unixepoch()",
                                     (binding,)).fetchone()
                    if not row:
                        raise PermissionError("confirmation expired or consumed")
                    return {"confirmation": row[0], "impact": impact}
                evidence = self.host.confirmation(ctx, confirmation)
                if (evidence["actor"] != ctx["actor"] or evidence["entry"] != ctx["entry"]
                        or evidence["work"] != ctx["work"] or evidence["event"] <= ctx["original"]
                        or evidence["confirms"] != confirmation):
                    raise PermissionError("separate original confirmation required")
                if db.execute("UPDATE confirmations SET consumed=? WHERE id=? AND binding=? AND consumed IS NULL AND expires>unixepoch()",
                              (evidence["event"], confirmation, binding)).rowcount != 1:
                    raise PermissionError("unavailable confirmation")
            db.execute("INSERT INTO effects VALUES(?,?,NULL)", (binding, operation))
        result = self.host.apply(ctx, name, args, operation)
        with self.transaction() as db:
            db.execute("UPDATE effects SET receipt=? WHERE binding=?", (encode(result), binding))
        return result

    def admin(self, session, method, template, parameters, body=None):
        from urllib.parse import quote
        import re
        if [method, template] not in self.catalog["operations"]:
            raise ValueError("unregistered admin operation")
        keys = set(re.findall(r"\{(\w+)\}", template))
        if keys != parameters.keys() or any(v in ("", ".", "..") or any(c in v for c in "/\\?#%")
                                            for v in parameters.values()):
            raise ValueError("invalid operation parameters")
        path = template.format(**{k: quote(v, safe="") for k, v in parameters.items()})
        # Forward to the original HTTP resource; only that resource grants read/write authority.
        return self.host.admin(session, method, path, body)
