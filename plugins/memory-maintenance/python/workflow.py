"""Durable workflow ownership. Only Host transactions can publish or write memory."""
import hashlib
import json
import math
import re
from datetime import timedelta
from zoneinfo import ZoneInfo

PYTHON = frozenset({"dream", "reflection", "episode", "resident"})
RUST = frozenset({"audit", "reembed", "hygiene"})


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def fingerprint(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def settings(env):
    enabled = env.get("MEMORY_DREAM_ENABLED", "true").lower()
    if enabled not in {"true", "false"}:
        raise ValueError("invalid Dream switch")
    batches = int(env.get("MEMORY_SELF_REFLECTION_MAX_BATCHES_PER_RUN",
                          env.get("MEMORY_SELF_REFLECTION_MAX_SESSIONS_PER_RUN", 32)))
    tokens = int(env.get("MEMORY_DREAM_MAX_OUTPUT_TOKENS", 16384))
    if min(tokens, batches) < 1:
        raise ValueError("invalid maintenance limit")
    hour = int(env.get("MEMORY_DREAM_SCHEDULE_HOUR", 5))
    poll = float(env.get("MEMORY_DREAM_POLL_SECONDS", 60))
    zone = env.get("MEMORY_DREAM_TIMEZONE", "Asia/Shanghai")
    ZoneInfo(zone)
    hours = [v.strip() for v in env.get("MEMORY_SELF_REFLECTION_SCHEDULE_HOURS", "4,12,20").split(",")]
    if (not 0 <= hour < 24 or not math.isfinite(poll) or poll <= 0 or
            any(not re.fullmatch("[0-9]+", v) or int(v) > 23 for v in hours)):
        raise ValueError("invalid maintenance schedule")
    return dict(enabled=enabled == "true", batches=batches, output_tokens=tokens, poll_seconds=poll,
                timezone=zone, hour=hour, reflection_hours=sorted(set(map(int, hours))))


def due_day(now, config):
    if now.tzinfo is None:
        raise ValueError("missing timezone")
    if not config["enabled"]:
        return None
    local = now.astimezone(ZoneInfo(config["timezone"]))
    return (local - timedelta(hours=config["hour"])).date().isoformat()


def source_proof(ids, owner, read):
    """Host resolves current canonical owner and visibility for each page."""
    keys = sorted(set(ids))
    if not keys or not owner or any(type(i) is not int or i < 1 for i in keys):
        raise ValueError("incomplete plan")
    state = []
    for offset in range(0, len(keys), 512):
        page = keys[offset:offset + 512]
        facts = read(page)
        if set(facts) != set(page):
            raise ValueError("missing source")
        for key in page:
            fact = facts[key]
            if (not fact["visible"] or fact["owner"] != owner or not fact["revision"]
                    or not fact["visibility"]):
                raise ValueError("source no longer owned")
            state.append((key, fact))
    return fingerprint(state)


class Workflow:
    """The ledger contains references and hashes, never model responses or original chat."""
    def __init__(self, db):
        self.db = db
        if db.in_transaction:
            raise ValueError("finish previous transaction")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS maintenance_jobs(
              job TEXT PRIMARY KEY, role TEXT NOT NULL, kind TEXT NOT NULL, scope TEXT NOT NULL,
              sources TEXT NOT NULL, proof TEXT NOT NULL, paid TEXT UNIQUE, result TEXT UNIQUE,
              state TEXT NOT NULL DEFAULT 'claimed'
            );
            CREATE TABLE IF NOT EXISTS workflow_archive(
              legacy TEXT PRIMARY KEY, state TEXT, fingerprint TEXT
            );
            CREATE TABLE IF NOT EXISTS episode_origin(
              singleton INTEGER PRIMARY KEY CHECK(singleton=1), watermark INTEGER NOT NULL
            );
        """)

    def claim(self, job, role, kind, owner, ids, read):
        if not job or not ((role == "python" and kind in PYTHON) or (role == "rust" and kind in RUST)):
            raise PermissionError("wrong maintenance role")
        keys = sorted(set(ids))
        signature = (job, role, kind, encode(owner), encode(keys), source_proof(keys, owner, read))
        with self.db:
            self.db.execute("""INSERT INTO maintenance_jobs(job,role,kind,scope,sources,proof)
                               VALUES(?,?,?,?,?,?) ON CONFLICT(job) DO NOTHING""", signature)
            existing = self.db.execute("SELECT * FROM maintenance_jobs WHERE job=?", (job,)).fetchone()
            if tuple(existing)[:6] != signature:
                raise ValueError("claim conflict")
        return existing[8]

    def checkpoint(self, job, paid):
        if not paid:
            raise ValueError("missing payment receipt")
        with self.db:
            if not self.db.execute("""UPDATE maintenance_jobs SET paid=?,state='paid'
                WHERE job=? AND state='claimed' AND role='python'""", (paid, job)).rowcount:
                current = self.db.execute("SELECT paid FROM maintenance_jobs WHERE job=?", (job,)).fetchone()
                if not current or current[0] != paid:
                    raise ValueError("payment conflict")

    def commit(self, job, host):
        # A retry after losing the Host response must query the same operation before applying.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT * FROM maintenance_jobs WHERE job=?", (job,)).fetchone()
            if not row or row[1] != "python" or row[8] not in ("paid", "applied"):
                raise ValueError("unpaid or foreign job")
            if row[8] == "applied":
                return row[7]
            with host.transaction() as tx:
                owner = json.loads(row[3])
                receipt = tx.lookup(job)
                if receipt is None:
                    tx.require_grant(row[2], owner)
                    if source_proof(json.loads(row[4]), owner, tx.read) != row[5]:
                        raise ValueError("source changed")
                    receipt = tx.apply(job, row[2], owner, row[6])
                if not isinstance(receipt, str) or not receipt:
                    raise ValueError("missing apply receipt")
            self.db.execute("UPDATE maintenance_jobs SET state='applied',result=? WHERE job=?", (receipt, job))
            return receipt

    def archive_rebuild(self, rows, watermark):
        if type(watermark) is not int or watermark < 0:
            raise ValueError("invalid episode origin")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO episode_origin VALUES(1,?)", (watermark,))
            if self.db.execute("SELECT watermark FROM episode_origin").fetchone()[0] != watermark:
                raise ValueError("episode origin changed")
            for row in rows:
                if type(row["id"]) not in (str, int) or row["id"] == "":
                    raise ValueError("missing legacy key")
                values = (str(row["id"]), row["state"], fingerprint(row))
                self.db.execute("INSERT OR IGNORE INTO workflow_archive VALUES(?,?,?)", values)
                current = self.db.execute("SELECT * FROM workflow_archive WHERE legacy=?", (values[0],)).fetchone()
                if tuple(current) != values:
                    raise ValueError("legacy rebuild conflict")

    def episode(self, job, scope, sources, read):
        keys = list(sources)
        origin = self.db.execute("SELECT watermark FROM episode_origin").fetchone()
        if not origin or not keys or min(keys) <= origin[0]:
            raise ValueError("pre-upgrade history")
        return self.claim(job, "python", "episode", scope, keys, read)

    def import_checkpoint(self, row, read):
        """Import existing preview IDs. Never infer payment from a nonempty output."""
        kind = row["kind"]
        if kind not in ("reflection", "dream") or not row.get("paid") or not row.get("proof"):
            return "unknown"
        sources = sorted(set(row["sources"]))
        if not sources:
            return "unknown"
        try:
            current = source_proof(sources, row["owner"], read)
        except ValueError:
            return "invalidated"
        if current != row["proof"]:
            return "invalidated"
        applied = row.get("receipt")
        if row.get("applied") and not applied:
            return "unknown"
        state = "applied" if applied else "paid"
        values = (row["job"], "python", kind, encode(row["owner"]), encode(sources),
                  current, row["paid"], applied, state)
        with self.db:
            self.db.execute("""INSERT INTO maintenance_jobs VALUES(?,?,?,?,?,?,?,?,?)
                               ON CONFLICT(job) DO NOTHING""", values)
            actual = tuple(self.db.execute("SELECT * FROM maintenance_jobs WHERE job=?", (row["job"],)).fetchone())
            if actual != values and not (actual[:7] == values[:7] and actual[8] == "applied" and not applied):
                raise ValueError("conflicting imported receipt")
            return actual[8]


def finish_dream(host, run, status):
    """The Host owns both the run transition and the state-event watermark."""
    if status not in {"completed", "partial_failed"}:
        raise ValueError("not publishable")
    with host.transaction() as tx:
        tx.require_grant("dream", run)
        if tx.run_status(run) != "running":
            return None
        tx.check_clusters(run)
        return tx.publish(run, status, tx.max_state_event_id(), tx.now())
