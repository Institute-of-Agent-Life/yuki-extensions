"""EXT-045 disposable stdio owner for the pinned upstream Echo package."""
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import queue
import shutil
import sqlite3
import tempfile
import sys
from types import SimpleNamespace


def offline(event, _args):
    if event in ("socket.connect", "socket.getaddrinfo", "subprocess.Popen"):
        raise RuntimeError("offline plugin only")


sys.addaudithook(offline)
base = Path(__file__).resolve().parent
folder = base / "com.example.echo"
jobs = Path(os.environ["YUKI_API10_JOBS"]).resolve(strict=True)
sys.path[:0] = [str(base / "src"), str(base / "python")]
from worker import Erasure, Host, publish, read, require, send
from api10_consumer import Consumer, revision
from yuki.plugin_host.approval import InMemoryApprovalStore
from yuki.plugin_host.extension_registry import ExtensionKind
from yuki.plugin_host.manifest import load_manifest
from yuki.plugin_host.models import PluginApprovalRecord
from yuki_plugin_sdk.errors import ManifestValidationError


class Storage:
    def __init__(self, db):
        self.db = db

    async def get(self, namespace, key):
        row = self.db.execute("SELECT value FROM kv WHERE space=? AND key=?", (namespace, key)).fetchone()
        return json.loads(row[0]) if row else None

    async def set(self, namespace, key, value):
        self.db.execute("INSERT OR REPLACE INTO kv VALUES(?,?,?)", (namespace, key, json.dumps(value)))


class Config:
    def __init__(self, store):
        self.store = store

    async def get(self, key, *, scope_type):
        require(scope_type == "global", "invalid config scope")
        return await self.store.get("config", key)

    async def set(self, key, value, *, scope_type):
        require(scope_type == "global", "invalid config scope")
        await self.store.set("config", key, value)


async def approve():
    manifest = load_manifest(folder, yuki_version="4.2.1")
    require(manifest.id == folder.name, "wrong API fixture")
    consumer = Consumer(InMemoryApprovalStore())
    digest = revision(folder)

    async def denied(expected, path=folder, error=PermissionError):
        try:
            async with consumer.running(path, SimpleNamespace(plugin_id=manifest.id), expected):
                raise AssertionError("unauthorized Echo started")
        except error:
            require(not consumer.registry.list() and not consumer.active, "registration leaked")

    await denied(digest)
    await consumer.approvals.approve(manifest, approved_by="isolated-operator")
    await denied("0" * 64)
    with tempfile.TemporaryDirectory(dir=jobs) as temp:
        changed = shutil.copytree(folder, Path(temp) / folder.name)
        spec = changed / "plugin.toml"
        original = spec.read_text()
        spec.write_text(original.replace('plugin_api = "10.0"', 'plugin_api = "9.9"'))
        await denied(revision(changed), changed, ManifestValidationError)
        spec.write_text(original.replace(f'version = "{manifest.version}"', 'version = "7.0.0"'))
        await denied(revision(changed), changed)
    require(await consumer.approvals.revoke(manifest.id), "failed to revoke")
    await denied(digest)
    record = await consumer.approvals.approve(manifest, approved_by="isolated-operator")
    with (base / "approval.json").open("x") as output:
        json.dump(dict(record=record.model_dump_json(), digest=digest), output)


async def execute(host, db, plan):
    op, event = plan["operation"], plan["event"]
    row = db.execute("SELECT event, receipt, erased FROM effects WHERE op=?", (op,)).fetchone()
    if row:
        if row[2] or row[0] != event:
            return dict(state="not_completed")
        return json.loads(row[1])
    approval = read(base / "approval.json")
    consumer = Consumer(InMemoryApprovalStore())
    await consumer.store.save(PluginApprovalRecord.model_validate_json(approval["record"]))
    store = Storage(db)
    context = SimpleNamespace(plugin_id=folder.name, storage=store, config=Config(store), current=None)
    async with consumer.running(folder, context, approval["digest"]) as registry:
        extension, = registry.list(kind=ExtensionKind.TOOL)
        tool = extension.registration
        item, = host.call("maintenance.history.page", dict(scope="own", purpose="reflect", event=event))["items"]
        require(item["event"] == event and item["offset"] == 0 and item["next_offset"] is None, "bad source")
        args = tool.input_model.model_validate(dict(text=item["text"]))
        answer = await tool.handler(args)
        require(answer.text == "Echo: " + item["text"], "wrong original effect")
    require(not consumer.registry.list() and not consumer.active, "Echo still registered")
    try:
        await tool.handler(args)
    except RuntimeError as exc:
        require(str(exc) == "Echo plugin is not running", "unexpected stop error")
    else:
        raise AssertionError("stopped tool remained callable")
    result = dict(state="completed", operation=op, count=answer.invocation_count, unloaded=True)
    db.execute("INSERT INTO effects VALUES(?,?,?,?,0)", (op, event, answer.text, json.dumps(result)))
    return result


def forget(db, frame):
    params = frame["params"]
    sources = set(params["sources"])
    with db:
        db.executemany("UPDATE effects SET event=NULL, body=NULL, receipt=NULL, erased=1 WHERE event=?",
                       [(source,) for source in sources])
    for path in jobs.glob("*.job"):
        if read(path)["event"] in sources:
            path.with_suffix(".result").unlink(missing_ok=True)
            path.with_suffix(".writing").unlink(missing_ok=True)
            path.unlink()
    send(id=frame["id"], result=dict(key=params["key"], watermark=params["watermark"],
                                    proof="Echo payload removed and original operation fenced"))


async def serve(db):
    host = Host()
    db.executescript("""
        PRAGMA secure_delete=ON;
        CREATE TABLE IF NOT EXISTS kv(space TEXT,key TEXT,value TEXT,PRIMARY KEY(space,key));
        CREATE TABLE IF NOT EXISTS effects(op TEXT PRIMARY KEY,event INTEGER,body TEXT,receipt TEXT,erased INTEGER);
    """)
    cleanup = os.environ.get("YUKI_PLUGIN_START_MODE") == "erasure_only"
    while True:
        try:
            try:
                host.receive(None if cleanup else .1)
            except queue.Empty:
                for path in sorted(jobs.glob("*.job")):
                    output = path.with_suffix(".result")
                    if not output.exists():
                        with db:
                            report = await execute(host, db, read(path))
                        publish(output, report)
                        break
        except Erasure as request:
            cleanup = True
            forget(db, request.args[0])


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["--approve"]:
        asyncio.run(approve())
    else:
        with closing(sqlite3.connect(jobs / "api10.sqlite")) as db:
            try:
                asyncio.run(serve(db))
            except EOFError:
                pass
