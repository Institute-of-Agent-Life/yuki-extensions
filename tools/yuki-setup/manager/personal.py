"""Personal controls, editable text skills and explicit publication."""
import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from .control import encode, fingerprint


class Personal:
    def __init__(self, manager, *, slots=128):
        self.manager = manager
        self.host = manager.host
        self.slots = slots
        self.path = Path(manager.path).with_name("skills.sqlite3")
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS skills(
                    name TEXT PRIMARY KEY, owner TEXT NOT NULL,
                    version INTEGER NOT NULL, published INTEGER NOT NULL, retired INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS versions(
                    name TEXT NOT NULL, version INTEGER NOT NULL, purpose TEXT NOT NULL,
                    body TEXT NOT NULL, source TEXT, PRIMARY KEY(name,version));
                CREATE TABLE IF NOT EXISTS changes(
                    operation TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, receipt TEXT NOT NULL);
            """)

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def personal(self, session, family, action, args, operation):
        if family not in ("memory", "preference", "automation"):
            raise PermissionError("personal control only")
        return self.manager.execute(session, f"/ai {family} {action}", args, operation)

    def visible(self, session, *, history=False):
        ctx = self.host.principal(session)
        if ctx.get("revoked"):
            raise PermissionError("revoked")
        with self.transaction() as db:
            return [dict(row) for row in db.execute(
                """SELECT name,version,published,retired FROM skills WHERE (published OR
                   (? AND (owner=? OR ?))) AND (? OR NOT retired) ORDER BY name""",
                (ctx["private"], ctx["actor"], ctx["operator"], history))]

    def read(self, session, name, version=None):
        ctx = self.host.principal(session)
        if ctx.get("revoked"):
            raise PermissionError("revoked")
        with self.transaction() as db:
            result = db.execute("""SELECT v.* FROM skills s JOIN versions v ON s.name=v.name
                WHERE s.name=? AND v.version=coalesce(?,s.version) AND
                ((s.published AND v.version=s.version) OR (? AND (s.owner=? OR ?)))""",
                (name, version, ctx["private"], ctx["actor"], ctx["operator"])).fetchone()
            if result is None:
                raise LookupError("no visible skill version")
            return dict(result)

    def change(self, session, operation, action, name, expected, *, purpose=None,
               body=None, rollback=None, publish=True):
        if action not in {"new", "edit", "rollback", "retire", "restore", "approve"}:
            raise ValueError("unsupported skill action")
        args = dict(name=name, expected=expected, purpose=purpose, body=body,
                    rollback=rollback, publish=publish)
        decision, ctx = self.manager.authorize(session, "/ai admin skill " + action, args)
        self.host.require_source(ctx, args)
        if not operation or not ctx["private"] or not 1 <= len(name) <= 64 or any(c.isspace() for c in name):
            raise ValueError("invalid skill operation")
        with self.transaction() as db:
            prior = db.execute("SELECT * FROM changes WHERE operation=?", (operation,)).fetchone()
            if prior:
                if prior["fingerprint"] != decision["binding"]:
                    raise ValueError("operation_conflict")
                return json.loads(prior["receipt"])
            row = db.execute("SELECT * FROM skills WHERE name=?", (name,)).fetchone()
            if row and row["owner"] != ctx["actor"] and not ctx["operator"]:
                raise PermissionError("not skill owner")
            if (row["version"] if row else 0) != expected or (action == "new") != (row is None):
                raise ValueError("version_conflict")
            active = bool(row and row["published"])
            retired = bool(row and row["retired"])
            version = expected
            if action in ("new", "edit", "rollback"):
                if row:
                    selected = rollback if action == "rollback" else expected
                    prior = db.execute("SELECT * FROM versions WHERE name=? AND version=?", (name, selected)).fetchone()
                    if not prior:
                        raise LookupError("unknown skill revision")
                    if purpose is None or action == "rollback":
                        purpose = prior["purpose"]
                    if body is None or action == "rollback":
                        body = prior["body"]
                if not purpose or not purpose.strip() or len(purpose) > 1024 or not body or not body.strip():
                    raise ValueError("purpose and complete text required")
                self.host.review_public_text(ctx, purpose, body)
                version += 1
                active = ctx["operator"]
                db.execute("INSERT INTO versions VALUES(?,?,?,?,?)", (name, version, purpose, body, ctx["original"]))
            elif action == "approve":
                if not ctx["operator"]:
                    raise PermissionError("approval required")
                active = bool(publish)
            else:
                retired = action == "retire"
            if active and not retired and db.execute(
                    "SELECT count(*) FROM skills WHERE published AND NOT retired AND name<>?", (name,)).fetchone()[0] >= self.slots:
                raise ValueError("skill seats exhausted")
            db.execute("""INSERT INTO skills VALUES(?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET
                version=excluded.version,published=excluded.published,retired=excluded.retired""",
                (name, ctx["actor"], version, active, retired))
            receipt = dict(name=name, version=version, published=active, retired=retired)
            db.execute("INSERT INTO changes VALUES(?,?,?)", (operation, decision["binding"], encode(receipt)))
            return receipt

    def export(self, session, name):
        self.manager.authorize(session, "/ai admin skill export", {"name": name})
        row = self.read(session, name)
        return {"name": name, "version": row["version"], "purpose": row["purpose"], "body": row["body"]}

    def install(self, session, url, operation, confirmation=None):
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("public https source required")
        _, ctx = self.manager.authorize(session, "/ai admin skill install", {"url": url})
        if not ctx["private"]:
            raise PermissionError("private installation only")
        # Host fetcher enforces public destinations, redirect policy and size limits.
        document = self.host.public_document(ctx, url)
        payload = {"source": url, "document": document, "source_digest": fingerprint(document)}
        return self.manager.execute(session, "/ai admin skill install", payload, operation, confirmation)
