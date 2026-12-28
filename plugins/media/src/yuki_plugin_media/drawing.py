"""Durable draw and sticker selection for the media wheel.

Only a trusted Host supplies route, read, write and delivery functions. The worker
never opens a user-supplied path or URL. A persisted claim is never dispatched again.
"""
import asyncio
import hashlib
import io
import json
import math
import sqlite3
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from PIL import Image


def encoded(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def picture(data):
    if not isinstance(data, bytes) or len(data) > 32 * 1024 * 1024:
        raise ValueError("invalid_image")
    with Image.open(io.BytesIO(data)) as image:
        if image.width * image.height > 40_000_000:
            raise ValueError("pixel_limit")
        image.load()
        return dict(format=image.format.lower(), width=image.width, height=image.height, sha256=digest(data))


def reference(item):
    if not isinstance(item, dict) or not isinstance(item.get("what"), str) or not item["what"].strip():
        raise ValueError("invalid_reference")
    fields = item.keys() - {"what"}
    if fields == {"event_id", "attachment"}:
        if all(type(item[k]) is int and item[k] >= n for k, n in (("event_id", 1), ("attachment", 0))):
            return
    if fields in ({"artifact_id"}, {"path"}):
        value = item[next(iter(fields))]
        if isinstance(value, str) and value.strip():
            return
    raise ValueError("invalid_reference")


class Drawings:
    """One worker per private installation. Scope comes from original Host authority."""

    def __init__(self, directory, host):
        self.path = Path(directory) / "drawings.sqlite3"
        self.host = host
        self.running = {}
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS runs(
                    id TEXT PRIMARY KEY, scope TEXT NOT NULL, request TEXT NOT NULL,
                    fingerprint TEXT NOT NULL, result TEXT NOT NULL, UNIQUE(scope,request));
                CREATE TABLE IF NOT EXISTS deliveries(
                    original TEXT PRIMARY KEY, scope TEXT NOT NULL, fingerprint TEXT NOT NULL, receipt TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS stickers(
                    scope TEXT NOT NULL, sha TEXT NOT NULL, source TEXT NOT NULL, tags TEXT NOT NULL,
                    PRIMARY KEY(scope,sha));
                CREATE TABLE IF NOT EXISTS history(
                    scope TEXT NOT NULL, original TEXT NOT NULL, record TEXT NOT NULL, PRIMARY KEY(scope,original));
            """)

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    async def draw(self, scope, request, arguments, wait_seconds=30):
        if not request or not scope:
            raise ValueError("missing_identity")
        args = json.loads(encoded(arguments))
        if args.keys() - {"prompt", "references", "aspect", "format"} or not isinstance(args.get("prompt"), str) or not args["prompt"].strip():
            raise ValueError("invalid_prompt")
        if args.get("aspect") not in (None, "square", "portrait", "landscape") or args.get("format") not in (None, "png", "jpeg", "webp"):
            raise ValueError("invalid_options")
        refs = args.get("references", [])
        if not isinstance(refs, list):
            raise ValueError("invalid_references")
        for item in refs:
            reference(item)
        run = str(uuid.uuid5(uuid.NAMESPACE_URL, f"yuki:draw:{request}"))
        fingerprint = digest(encoded(args).encode())
        with self.db() as db:
            archived = db.execute("SELECT id,fingerprint FROM runs WHERE scope=? AND request=?", (scope, request)).fetchone()
            if archived:
                run = archived[0]
            prior = db.execute("SELECT scope,fingerprint FROM runs WHERE id=?", (run,)).fetchone()
        if prior:
            if prior != (scope, fingerprint):
                raise ValueError("request_conflict")
            return await self.read(scope, run, wait_seconds)
        route = await self.host.image_route(scope, editing=bool(refs))
        if not route or not route.get("api") or not route.get("model"):
            return {"ok": False, "error": "no_image_model"}
        if len(refs) > route["max_references"]:
            return {"ok": False, "error": "too_many_references"}
        originals = []
        for item in refs:
            data = await self.host.open(scope, item)
            await asyncio.to_thread(picture, data)
            originals.append(data)
        await self.host.authorize(scope, "draw", request)
        with self.db() as db:
            claim = db.execute("INSERT OR IGNORE INTO runs VALUES(?,?,?,?,?)", (
                run, scope, request, fingerprint, encoded({"status": "unknown", "payment": "unknown"})))
            if not claim.rowcount:
                prior = db.execute("SELECT scope,fingerprint FROM runs WHERE id=?", (run,)).fetchone()
                if prior != (scope, fingerprint):
                    raise ValueError("request_conflict")
            else:
                task = asyncio.create_task(self._generate(scope, run, request, args, route, originals))
                self.running[run] = task
                task.add_done_callback(lambda _: self.running.pop(run, None))
        return await self.read(scope, run, wait_seconds)

    async def _generate(self, scope, run, request, args, route, originals):
        result = {"status": "unknown", "payment": "unknown", "model": route["model"]}
        try:
            await self.host.authorize(scope, "draw", request)
            answer = await self.host.generate(route, run, args, originals)
            cost = answer.get("reported_cost")
            if cost is not None and (type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0):
                raise ValueError("invalid_quote")
            result.update(payment="unquoted" if cost is None else "reported", reported_cost=cost)
            if answer.get("error"):
                result.update(status="failed", error=answer["error"])
            else:
                images = result["images"] = []
                for i, data in enumerate(answer["pictures"], 1):
                    facts = await asyncio.to_thread(picture, data)
                    suffix = "jpg" if facts["format"] == "jpeg" else facts["format"]
                    if suffix not in ("jpg", "png", "webp"):
                        raise ValueError("invalid_image")
                    path = f"/workspace/drawings/{run[:8]}-{i}.{suffix}"
                    await self.host.authorize(scope, "draw", request)
                    await self.host.write(scope, path, data, f"draw:{run}:{i}")
                    images.append(dict(facts, path=path))
                if not images:
                    raise ValueError("missing_image")
                result["status"] = "succeeded"
        except PermissionError:
            result.update(status="failed", error="revoked")
        except Exception:
            if result["payment"] != "unknown":
                result.update(status="failed", error="image_not_stored")
        finally:
            with self.db() as db:
                db.execute("UPDATE runs SET result=? WHERE id=? AND scope=?", (encoded(result), run, scope))

    async def read(self, scope, run, wait_seconds=0):
        await self.host.authorize(scope, "view", run)
        if task := self.running.get(run):
            await asyncio.wait([task], timeout=wait_seconds)
            if not task.done():
                return {"kind": "draw", "run_id": run, "status": "running", "pending": True}
            task.result()
        with self.db() as db:
            row = db.execute("SELECT result FROM runs WHERE id=? AND scope=?", (run, scope)).fetchone()
        if not row:
            raise LookupError("unknown_draw")
        return dict(json.loads(row[0]), kind="draw", run_id=run)

    async def preview(self, scope, run, index):
        item = (await self.read(scope, run))["images"][index]
        return await self._verified(scope, {"path": item["path"]}, item["sha256"])

    async def _verified(self, scope, source, sha):
        data = await self.host.open(scope, source)
        if digest(data) != sha:
            raise ValueError("original_changed")
        return data

    async def collect(self, scope, source, tags):
        data = await self.host.open(scope, source)
        sha = (await asyncio.to_thread(picture, data))["sha256"]
        if not all(isinstance(t, str) and 0 < len(t) <= 64 for t in tags) or len(tags) > 24:
            raise ValueError("invalid_tags")
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO stickers VALUES(?,?,?,?)", (scope, sha, encoded(source), encoded(tags)))
        return sha

    async def stickers(self, scope, goal):
        await self.host.authorize(scope, "view", goal)
        with self.db() as db:
            rows = db.execute("SELECT sha,source,tags FROM stickers WHERE scope=? ORDER BY sha", (scope,)).fetchall()
        matches = []
        for sha, source, raw_tags in rows:
            tags = json.loads(raw_tags)
            if not any(tag.casefold() in goal.casefold() for tag in tags):
                continue
            try:
                await self._verified(scope, json.loads(source), sha)
            except (PermissionError, FileNotFoundError, ValueError):
                continue
            matches.append({"sha256": sha, "tags": tags})
        return matches

    async def send(self, scope, original, selection, destination):
        """One explicit selection, one immutable Social operation, no retry after a lost response."""
        await self.host.authorize(scope, "send", destination)
        fp = digest(encoded([selection, destination]).encode())
        if not original:
            raise ValueError("missing_delivery_key")
        with self.db() as db:
            old = db.execute("SELECT scope,fingerprint,receipt FROM deliveries WHERE original=?", (original,)).fetchone()
        if old:
            if old[:2] != (scope, fp):
                raise ValueError("delivery_conflict")
            return json.loads(old[2])
        if selection.keys() == {"run_id", "index"} and type(selection["index"]) is int and selection["index"] >= 0:
            content = await self.preview(scope, selection["run_id"], selection["index"])
        elif selection.keys() == {"sticker"}:
            with self.db() as db:
                row = db.execute("SELECT source FROM stickers WHERE scope=? AND sha=?", (scope, selection["sticker"])).fetchone()
            if not row:
                raise LookupError("unknown_sticker")
            content = await self._verified(scope, json.loads(row[0]), selection["sticker"])
        else:
            raise ValueError("bad_selection")
        await self.host.authorize(scope, "send", destination)
        with self.db() as db:
            claim = db.execute("INSERT OR IGNORE INTO deliveries VALUES(?,?,?,?)", (
                original, scope, fp, encoded({"status": "unknown"})))
            if not claim.rowcount:
                old = db.execute("SELECT scope,fingerprint,receipt FROM deliveries WHERE original=?", (original,)).fetchone()
                if old[:2] != (scope, fp):
                    raise ValueError("delivery_conflict")
                return json.loads(old[2])
        try:
            receipt = await self.host.send(scope, original, destination, content, sticker="sticker" in selection)
            if receipt["status"] not in ("sent", "failed", "unknown"):
                raise ValueError("invalid_receipt")
        except Exception:
            receipt = {"status": "unknown"}
        with self.db() as db:
            db.execute("UPDATE deliveries SET receipt=? WHERE original=?", (encoded(receipt), original))
        return receipt
