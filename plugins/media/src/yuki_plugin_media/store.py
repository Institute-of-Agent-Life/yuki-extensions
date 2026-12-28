"""The plugin's own record of what it bought: asr.sqlite3 in its working folder, schema version 1 in SQLite's
user_version.

One answer per key, the key being the MIME, the original's SHA-256, the route and the installation revision the Host
names with each call, which fixes the route's model and frozen profile. So the same original voice delivered again, in
any event, call or worker generation, finds what was bought for it on that route. Each answer is one purchase
instance, made under the authority of one source, its buyer. It is pending from just before its request is sent until
the Host gives the request's receipt, unknown while the Host does not say whether the provider took it, then a
response with its transcript, or refused: bought and unusable. A pending answer whose request the Host refused, or
never answered, has the reason awaits_reconciliation: the Host may hold that request, so it is asked for again by the
very same request and never bought anew. Every write names its purchase instance, so a job of an earlier purchase
never writes into a later one under the same key.

The sources a finished answer was given to hold it. Forgetting a source revokes every purchase it bought that is not
finished, whoever else waits for it, and drops its holds; a finished answer stays while another source holds it, and
is deleted, with secure_delete on, once none does.

A file is written only when it is exactly this version's schema, read without writing: its user_version and every
table, column, key, constraint and index as this version creates them. Any other file is never written: every call
and every forget is refused, and the file kept as it is."""

import sqlite3
import threading
from pathlib import Path

from . import Unavailable

SCHEMA = 1
NAME = "asr.sqlite3"
TABLES = """
CREATE TABLE answers(
    key TEXT PRIMARY KEY,
    instance TEXT NOT NULL UNIQUE,
    mime TEXT NOT NULL,
    original TEXT NOT NULL,
    route TEXT NOT NULL,
    revision TEXT NOT NULL,
    buyer_event INTEGER NOT NULL,
    buyer_slot INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending', 'unknown', 'response', 'refused')),
    params TEXT NOT NULL,
    request TEXT,
    logical TEXT,
    root TEXT,
    text TEXT CHECK((state = 'response') = (text IS NOT NULL)),
    usage TEXT,
    reason TEXT
);
CREATE TABLE holders(
    key TEXT NOT NULL REFERENCES answers(key) ON DELETE CASCADE,
    event INTEGER NOT NULL,
    slot INTEGER NOT NULL,
    PRIMARY KEY(key, event, slot)
);
CREATE INDEX holders_by_event ON holders(event);
CREATE INDEX answers_by_buyer ON answers(buyer_event);
"""
COLUMNS = ("key", "instance", "mime", "original", "route", "revision", "buyer_event", "buyer_slot", "state", "params",
           "request", "logical", "root", "text", "usage", "reason")
FINISHED = ("response", "refused")
SELECT = f"SELECT {', '.join(COLUMNS)} FROM answers"


def shape(db):
    """Every table, index and key of a database as SQLite keeps it, with the statement that made it."""
    return sorted(db.execute("SELECT type, name, tbl_name, coalesce(sql, '') FROM sqlite_master").fetchall())


def expected():
    db = sqlite3.connect(":memory:")
    try:
        db.executescript(TABLES)
        return shape(db)
    finally:
        db.close()


def version_of(path):
    """The schema version a file holds, read without writing it: 0 for a file with no tables yet. Unavailable for
    a file this version cannot read and write as its own."""
    try:
        db = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
        try:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            found = shape(db)
        finally:
            db.close()
    except sqlite3.Error:
        raise Unavailable("asr_store_unreadable") from None
    if version > SCHEMA:
        raise Unavailable("asr_store_newer")
    if version == SCHEMA and found == expected():
        return version
    if version == 0 and not found:
        return 0
    raise Unavailable("asr_store_unreadable")


def row_of(row):
    return dict(zip(COLUMNS, row)) if row else None


class Store:
    """One connection, one lock: every operation is short and none waits on the Host. sqlite3.Error from any of them
    leaves the file as it was."""

    def __init__(self, folder):
        self.path = Path(folder) / NAME
        found = version_of(self.path) if self.path.exists() else 0
        self.lock = threading.Lock()
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=1.0)
        self.db.execute("PRAGMA secure_delete = ON")
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA journal_mode = DELETE")
        if found == 0:
            self.db.executescript("BEGIN IMMEDIATE;" + TABLES + f"PRAGMA user_version = {SCHEMA}; COMMIT;")

    def close(self):
        with self.lock:
            self.db.close()

    def find(self, key, source):
        """The answer for key, as it is; a finished one is held by source from now on."""
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = row_of(self.db.execute(SELECT + " WHERE key=?", (key,)).fetchone())
            if row and row["state"] in FINISHED:
                self.db.execute("INSERT OR IGNORE INTO holders(key, event, slot) VALUES(?, ?, ?)", (key, *source))
        return row

    def hold(self, key, instance, source):
        """The finished answer of the purchase instance, held by source from now on; None when it is not finished
        or no longer there."""
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = row_of(self.db.execute(SELECT + " WHERE key=? AND instance=?", (key, instance)).fetchone())
            if not row or row["state"] not in FINISHED:
                return None
            self.db.execute("INSERT OR IGNORE INTO holders(key, event, slot) VALUES(?, ?, ?)", (key, *source))
        return row

    def record(self, key, instance, mime, original, route, revision, buyer, params):
        """A new purchase, pending, with the request it is about to send, held by its buyer. False when an answer
        for key is already recorded."""
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("INSERT INTO answers(key, instance, mime, original, route, revision, buyer_event, "
                                "buyer_slot, state, params) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                                (key, instance, mime, original, route, revision, *buyer, params))
            except sqlite3.IntegrityError:
                return False
            self.db.execute("INSERT INTO holders(key, event, slot) VALUES(?, ?, ?)", (key, *buyer))
        return True

    def update(self, key, instance, states, **values):
        """Whether the purchase instance under key, still in one of states, took values. A purchase revoked or
        forgotten meanwhile is gone, and nothing is written for it."""
        names = ", ".join(f"{k}=?" for k in values)
        marks = ", ".join("?" for _ in states)
        with self.lock, self.db:
            done = self.db.execute(f"UPDATE answers SET {names} WHERE key=? AND instance=? AND state IN ({marks})",
                                   (*values.values(), key, instance, *states)).rowcount
        return done == 1

    def drop(self, key, instance):
        """The purchase instance under key deleted, unfinished: the Host proved nothing of it was taken, or erased
        the source it was bought for."""
        with self.lock, self.db:
            self.db.execute("DELETE FROM answers WHERE key=? AND instance=? AND state IN ('pending', 'unknown')",
                            (key, instance))

    def forget(self, events):
        """The keys whose answer is gone: every unfinished purchase an event bought revoked, the events' holds
        dropped, and every answer left without a hold deleted, in one transaction."""
        if not events:
            return set()
        marks = ", ".join("?" for _ in events)
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            revoked = {r[0] for r in self.db.execute(
                f"SELECT key FROM answers WHERE buyer_event IN ({marks}) AND state IN ('pending', 'unknown')",
                events)}
            held = {r[0] for r in self.db.execute(f"SELECT key FROM holders WHERE event IN ({marks})", events)}
            self.db.execute(f"DELETE FROM holders WHERE event IN ({marks})", events)
            gone = {k for k in held - revoked
                    if self.db.execute("SELECT 1 FROM holders WHERE key=? LIMIT 1", (k,)).fetchone() is None}
            for key in revoked | gone:
                self.db.execute("DELETE FROM answers WHERE key=?", (key,))
        return revoked | gone
