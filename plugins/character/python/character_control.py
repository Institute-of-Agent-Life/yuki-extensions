"""Character control facade and per-platform application receipts."""
import hashlib
import json
import sqlite3


def document_revision(content: bytes) -> str:
    return "sha256:" + hashlib.sha256(content).hexdigest()


def control(call, handle, action, body=None):
    routes = {"public": "character.public", "identity": "character.identity", "soul": "character.soul.read",
              "read": "character.get", "update": "character.update", "save_soul": "character.soul.save",
              "reload_soul": "character.soul.reload"}
    if not handle or action not in routes:
        raise ValueError("invalid character operation")
    method = routes[action]
    request = dict(handle=handle, method=method)
    if action in {"update", "save_soul", "reload_soul"}:
        fields = {"request_id"}
        if action == "update":
            fields.update(("display_name", "slug", "accent", "bio", "expected_revision"))
        if action == "save_soul":
            fields.update(("content", "expected_revision"))
        if not isinstance(body, dict) or not body.get("request_id") or not set(body) <= fields:
            raise ValueError("invalid write body")
        if action != "reload_soul" and "expected_revision" not in body:
            raise ValueError("missing revision")
        if action == "save_soul" and (not isinstance(body.get("content"), str)
                                      or len(body["content"].encode()) > 1024 * 1024):
            raise ValueError("invalid SOUL")
        return call("control.write", dict(request, body=body))
    if body is not None:
        raise ValueError("unexpected write body")
    return call("control.read", dict(request, args={}))


def asset(fetch, character, revision, version):
    if type(revision) is not int or revision < 1:
        raise ValueError("invalid avatar revision")
    data = fetch(character, revision, version)
    if not data or hashlib.sha256(data).hexdigest() != version:
        raise ValueError("avatar missing or changed")
    return data


class Applications:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS avatar (
            character TEXT, revision INTEGER, version TEXT NOT NULL, PRIMARY KEY(character,revision));
          CREATE TABLE IF NOT EXISTS application (
            character TEXT, revision INTEGER, platform TEXT, account TEXT, operation TEXT UNIQUE,
            status TEXT, PRIMARY KEY(character,revision,platform,account));
        """)

    def register(self, character, revision, version):
        self.db.execute("INSERT OR IGNORE INTO avatar VALUES (?,?,?)", (character, revision, version))
        row = self.db.execute("SELECT version FROM avatar WHERE character=? AND revision=?",
                              (character, revision)).fetchone()
        if not row or row[0] != version:
            raise ValueError("conflicting avatar revision")

    def apply(self, *, character, revision, version, platform, account, operation, host):
        key = (character, revision, platform, account)
        if not host.authorized(*key):
            raise PermissionError("character write denied")
        if not all((character, platform, account, operation)):
            raise ValueError("missing publication identity")
        if host.current(character) != (revision, version):
            raise ValueError("stale character avatar")
        data = asset(host.read_asset, character, revision, version)
        with self.db:
            self.register(character, revision, version)
            previous = self.db.execute("""SELECT operation,status FROM application
                WHERE character=? AND revision=? AND platform=? AND account=?""", key).fetchone()
            if previous:
                if previous[0] != operation:
                    raise ValueError("original publication required")
                if previous[1] != "unknown":
                    return previous[1]
            else:
                self.db.execute("INSERT INTO application VALUES (?,?,?,?,?,'unknown')", (*key, operation))
        # Once reserved, an uncertain receipt can only be looked up, including after a process restart.
        try:
            if previous:
                status = host.lookup(*key, operation)
            else:
                status = host.publish(*key, operation, data)
        except (ConnectionError, TimeoutError):
            return "unknown"
        if status not in {"applied", "unsupported", "failed"}:
            return "unknown"
        with self.db:
            self.db.execute("UPDATE application SET status=? WHERE operation=? AND status='unknown'",
                            (status, operation))
        return status
