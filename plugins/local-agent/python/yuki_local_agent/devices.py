"""Device authority belongs to the Host. Store only device bindings, shares and dispatch state."""
import asyncio
from dataclasses import dataclass
import hashlib
import json
import sqlite3
from uuid import uuid4

from yuki.external_agents.transport import DeviceConnection, DeviceConnections
from .wire import Catalog, CONNECTOR_PROTOCOL, MIN_CONNECTOR_PROTOCOL


@dataclass(frozen=True)
class Binding:
    device: str
    installation: str
    service: str
    owner: str
    purpose: str = "connector"


class Devices:
    def __init__(self, path, authority):
        self.authority = authority
        self.receive_event = None
        self.connections = DeviceConnections()
        self.tasks = {}
        self.db = sqlite3.connect(path, timeout=3)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS devices (
                device TEXT PRIMARY KEY, installation TEXT, service TEXT, owner TEXT, revoked TEXT,
                UNIQUE (installation,service)
            );
            CREATE TABLE IF NOT EXISTS instances (
                device TEXT REFERENCES devices, local TEXT, id TEXT UNIQUE, driver TEXT, label TEXT,
                PRIMARY KEY(device,local)
            );
            CREATE TABLE IF NOT EXISTS shares (
                request TEXT PRIMARY KEY, instance TEXT REFERENCES instances(id), owner TEXT,
                person TEXT, action TEXT, revoked TEXT UNIQUE
            );
            CREATE TABLE IF NOT EXISTS dispatch (
                device TEXT REFERENCES devices, request TEXT, fingerprint TEXT, actor TEXT,
                status TEXT NOT NULL, PRIMARY KEY(device,request)
            );
        """)

    def register(self, binding):
        if binding.purpose != "connector" or not self.authority.current(binding):
            raise PermissionError("device revoked")
        fields = (binding.device, binding.installation, binding.service, binding.owner)
        if not all(isinstance(x, str) and x for x in fields):
            raise PermissionError("incomplete device identity")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO devices VALUES(?,?,?,?,NULL)", fields)
            if self.binding(binding.device) != binding:
                raise PermissionError("device binding changed")

    def binding(self, device):
        row = self.db.execute("SELECT * FROM devices WHERE device=? AND revoked IS NULL", (device,)).fetchone()
        if row is None:
            raise PermissionError("unknown device")
        binding = Binding(row["device"], row["installation"], row["service"], row["owner"])
        if not self.authority.current(binding):
            raise PermissionError("device revoked")
        return binding

    async def revoke(self, owner, device, key):
        current = self.binding(device)
        if not key or not self.authority.same_person(owner, current.owner):
            raise PermissionError("owner required")
        with self.db:
            self.db.execute("UPDATE devices SET revoked=? WHERE device=?", (key, device))
        if self.connections.online(device):
            connection = self.connections.get(device)
            self.connections.detach(connection)
            await connection.socket.close(code=4401, reason="device_revoked")

    async def attach(self, binding, socket, hello):
        if not isinstance(hello, dict) or hello.get("type") != "hello":
            raise ValueError("connector_hello_required")
        snapshot = Catalog.parse(binding.device, hello, hello=True)
        self.register(binding)
        conn = DeviceConnection(binding.device, socket)
        await self.connections.attach(conn)
        try:
            if not self.update(conn, snapshot, hello):
                raise PermissionError('device superseded')
        except BaseException:
            self.connections.detach(conn)
            raise
        return conn

    def update(self, conn, snapshot, frame):
        if not self.connections.current(conn):
            return False
        self.binding(conn.device_id)
        with self.db:
            for item in snapshot.instances:
                self.db.execute("""INSERT INTO instances VALUES(?,?,?,?,?)
                               ON CONFLICT(device,local) DO UPDATE SET label=excluded.label
                               WHERE driver=excluded.driver""",
                                (conn.device_id, item.local_id, str(uuid4()), item.driver, item.label))
                if self.db.execute("SELECT changes()").fetchone()[0] != 1:
                    raise ValueError("driver changed under existing grants")
        active = {item["id"] for item in frame["instances"] if item.get("status", "available") == "available"}
        conn.instances = active
        conn.declared = {s.local_id: s.capabilities for s in snapshot.instances if s.local_id in active}
        conn.models = {s.local_id: list(s.models) for s in snapshot.instances if s.local_id in active}
        conn.owners = {s.local_id: s.owners for s in snapshot.instances
                       if s.local_id in active and "followup" in s.capabilities}
        conn.device_capabilities = dict(receive_files=snapshot.receive_files, fetch_files=snapshot.fetch_files,
                                        full_access=snapshot.full_access)
        if snapshot.device_version:
            conn.device_capabilities["version"] = snapshot.device_version
        return True

    async def serve(self, socket):
        principal = await self.authority.authenticate(socket)
        if not principal or principal.purpose != "connector" or not self.authority.current(principal):
            await socket.close(code=4401)
            return
        await socket.accept()
        try:
            hello = await asyncio.wait_for(socket.receive_json(), 10)
            conn = await self.attach(principal, socket, hello)
        except PermissionError:
            await socket.close(code=4401)
            return
        except (ValueError, TimeoutError) as exc:
            await socket.close(code=1008, reason=str(exc) if isinstance(exc, ValueError) else "hello_timeout")
            return
        try:
            while self.connections.current(conn):
                frame = await socket.receive_json()
                if not self.connections.current(conn):
                    return
                self.binding(conn.device_id)
                if not isinstance(frame, dict):
                    raise ValueError("invalid frame")
                kind = frame.get("type")
                if kind == "ping":
                    await conn.send({"type": "pong"})
                elif kind == "catalog":
                    snapshot = Catalog.parse(conn.device_id, frame, hello=False)
                    if self.update(conn, snapshot, frame) and self.connections.current(conn):
                        await conn.send({"type": "catalog_ack"})
                elif kind == "event" and self.receive_event is not None:
                    ack = self.receive_event(conn.device_id, frame)
                    if self.connections.current(conn):
                        await conn.send(ack)
                elif kind == "response":
                    conn.respond(frame)
                else:
                    raise ValueError("unknown connector message")
        except EOFError:
            return
        except PermissionError:
            await socket.close(code=4401)
        except ValueError:
            await socket.close(code=1011, reason="invalid_connector_message")
        finally:
            self.connections.detach(conn)

    def catalog(self, actor):
        devices, instances = [], []
        for row in self.db.execute("SELECT device FROM devices WHERE revoked IS NULL"):
            device = row["device"]
            try:
                binding = self.binding(device)
            except PermissionError:
                continue
            owner = self.authority.same_person(actor, binding.owner)
            connected = self.connections.online(device)
            found = []
            for item in self.db.execute("SELECT * FROM instances WHERE device=?", (device,)):
                if not owner and not self.granted(actor, item["id"]):
                    continue
                found.append(dict(id=item["id"], local_id=item["local"], device_id=device, driver=item["driver"],
                                  label=item["label"], **self.connections.availability(device, item["local"])))
            if owner or found:
                info = dict(id=device, online=connected, label=device)
                if owner and connected:
                    info["device_capabilities"] = self.connections.get(device).device_capabilities.copy()
                devices.append(info)
                instances.extend(found)
        return dict(devices=devices, instances=instances, min_connector_protocol=MIN_CONNECTOR_PROTOCOL,
                    connector_protocol=CONNECTOR_PROTOCOL)

    def granted(self, actor, instance, action=None):
        shares = self.db.execute("SELECT person,action FROM shares WHERE instance=? AND revoked IS NULL", (instance,))
        return any((action is None or s["action"] == action) and self.authority.same_person(actor, s["person"])
                   for s in shares)

    def share(self, actor, instance, person, action, key):
        item = self.db.execute("SELECT * FROM instances WHERE id=?", (instance,)).fetchone()
        if item is None or not key or not self.authority.same_person(actor, self.binding(item["device"]).owner):
            raise PermissionError("owner required")
        if not self.authority.allow_share(actor, instance, person, action):
            raise PermissionError("sharing refused")
        values = (key, instance, actor, person, action)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO shares VALUES(?,?,?,?,?,NULL)", values)
            actual = self.db.execute("SELECT * FROM shares WHERE request=?", (key,)).fetchone()
            if tuple(actual) != (*values, None):
                raise ValueError("share request conflict")

    def unshare(self, actor, request, key):
        item = self.db.execute("SELECT owner,revoked FROM shares WHERE request=?", (request,)).fetchone()
        if not item or not key or not self.authority.same_person(actor, item["owner"]):
            raise PermissionError("owner required")
        if item["revoked"] and item["revoked"] != key:
            raise ValueError("revocation conflict")
        with self.db:
            self.db.execute("UPDATE shares SET revoked=? WHERE request=?", (key, request))

    async def dispatch(self, actor, instance, command):
        item = self.db.execute("SELECT * FROM instances WHERE id=?", (instance,)).fetchone()
        if not item or command.get("instance_id") != item["local"]:
            raise PermissionError("invalid instance")
        device, local = item["device"], item["local"]
        if not self.authority.same_person(actor, self.binding(device).owner) and not self.granted(
                actor, instance, command["action"]):
            raise PermissionError("not authorized")
        key = (device, command["id"])
        canonical = json.dumps(command, sort_keys=True, allow_nan=False).encode()
        fingerprint = hashlib.sha256(canonical).hexdigest()
        command = json.loads(canonical)
        original = self.db.execute("SELECT * FROM dispatch WHERE device=? AND request=?", key).fetchone()
        if original:
            if original["fingerprint"] != fingerprint or original["actor"] != actor:
                raise ValueError("request conflict")
            task = self.tasks.get(key)
            return await asyncio.shield(task[2]) if task else {"status": original["status"]}
        if not self.connections.online(device):
            return {"error": "device_offline", "executed": False, "pending": False}
        conn = self.connections.get(device)
        if command["action"] not in conn.declared.get(local, ()):
            raise PermissionError("unavailable instance or capability")
        if key in self.tasks:
            if self.tasks[key][:2] != (fingerprint, actor):
                raise ValueError("request conflict")
            return await asyncio.shield(self.tasks[key][2])

        async def deliver():
            try:
                if not self.connections.current(conn):
                    return {"error": "device_offline", "executed": False}
                bound = self.binding(device)
                if not self.authority.same_person(actor, bound.owner) and not self.granted(actor, instance, command["action"]):
                    raise PermissionError("grant revoked before dispatch")
                if (command["action"] not in conn.declared.get(local, ())
                        or not self.authority.allow_dispatch(actor, bound, instance, command)):
                    raise PermissionError("dispatch refused")
                with self.db:
                    self.db.execute("INSERT INTO dispatch VALUES(?,?,?,?,'unknown')", (*key, fingerprint, actor))
                result = await conn.request(command)
                with self.db:
                    self.db.execute("UPDATE dispatch SET status='answered' WHERE device=? AND request=?", key)
                return result
            except ConnectionError:
                return {"status": "unknown"}
            finally:
                self.tasks.pop(key, None)

        self.tasks[key] = (fingerprint, actor, asyncio.create_task(deliver()))
        return await asyncio.shield(self.tasks[key][2])
