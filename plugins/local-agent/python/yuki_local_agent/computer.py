"""Device-local authority is independent of agent access and server roles."""
from dataclasses import dataclass


@dataclass(frozen=True)
class FileRoute:
    device: str
    capability: str
    actor: str
    share: str | None
    path: str


class ComputerAccess:
    def __init__(self, devices):
        self.devices = devices
        self.db = devices.db
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS inbox_shares(
                id TEXT PRIMARY KEY, device TEXT REFERENCES devices, owner TEXT, grantee TEXT, revoked TEXT UNIQUE
            );
            CREATE TABLE IF NOT EXISTS file_routes(
                transfer TEXT PRIMARY KEY, device TEXT, capability TEXT, actor TEXT, share TEXT, path TEXT
            );
            CREATE TABLE IF NOT EXISTS terminal_sources(
                run TEXT PRIMARY KEY, device TEXT REFERENCES devices, owner TEXT
            );
        """)

    def owner(self, actor, device):
        owner = self.devices.binding(device).owner
        if not self.devices.authority.same_person(actor, owner):
            raise PermissionError("owner_required")
        return owner

    def share(self, actor, device, grantee, key):
        owner = self.owner(actor, device)
        if not key or not grantee or not self.devices.authority.allow_inbox(owner, device, grantee):
            raise PermissionError("share_refused")
        with self.db:
            values = key, device, owner, grantee
            self.db.execute("INSERT OR IGNORE INTO inbox_shares VALUES(?,?,?,?,NULL)", values)
            item = self.db.execute("SELECT * FROM inbox_shares WHERE id=?", (key,)).fetchone()
            if tuple(item) != (*values, None):
                raise ValueError("share_conflict")

    def revoke(self, actor, share, key):
        row = self.db.execute("SELECT * FROM inbox_shares WHERE id=?", (share,)).fetchone()
        if not row or not key or not self.devices.authority.same_person(actor, row["owner"]):
            raise PermissionError("owner_required")
        with self.db:
            result = self.db.execute("""UPDATE inbox_shares SET revoked=?
                                    WHERE id=? AND (revoked IS NULL OR revoked=?)""", (key, share, key))
            if not result.rowcount:
                raise ValueError("revocation_conflict")

    def check_file(self, transfer, route: FileRoute):
        """Called for each chunk. The Connector resolves the actual path under its own home."""
        if not transfer or route.capability not in {"receive_files", "fetch_files"}:
            raise ValueError("invalid_transfer")
        binding = self.devices.binding(route.device)
        if route.share is None:
            self.owner(route.actor, route.device)
        else:
            grant = self.db.execute("SELECT * FROM inbox_shares WHERE id=? AND revoked IS NULL", (route.share,)).fetchone()
            if not grant or grant["device"] != route.device or grant["owner"] != binding.owner or not (
                    self.devices.authority.same_person(route.actor, grant["grantee"])):
                raise PermissionError("share_unavailable")
            path = route.path
            if (not path or path.startswith(("/", "~")) or any(c in path for c in ("\\", "\0", ":"))
                    or any(part in {"", ".", ".."} for part in path.split("/"))
                    or (route.capability == "receive_files" and "/" in path)):
                raise ValueError("outside_received_folder")
        caps = self.devices.connections.get(route.device).device_capabilities
        if not caps.get("full_access") or not caps.get(route.capability):
            raise PermissionError("device_capability_unavailable")
        with self.db:
            values = (transfer, route.device, route.capability, route.actor, route.share, route.path)
            self.db.execute("INSERT OR IGNORE INTO file_routes VALUES(?,?,?,?,?,?)", values)
            item = self.db.execute("SELECT * FROM file_routes WHERE transfer=?", (transfer,)).fetchone()
            if tuple(item) != values:
                raise ValueError("transfer_target_mismatch")

    def terminal(self, actor, device, run, action):
        owner = self.owner(actor, device)
        if not run or action not in {"exec", "input", "read", "cancel"}:
            raise ValueError("invalid_terminal_operation")
        if action in {"exec", "input"}:
            if not self.devices.connections.get(device).device_capabilities.get("full_access"):
                raise PermissionError("full_access_required")
        with self.db:
            row = self.db.execute("SELECT * FROM terminal_sources WHERE run=?", (run,)).fetchone()
            if row is None:
                if action != "exec":
                    raise ValueError("run_not_found")
                self.db.execute("INSERT INTO terminal_sources VALUES(?,?,?)", (run, device, owner))
            elif tuple(row) != (run, device, owner):
                raise ValueError("run_not_found")
            elif action == "exec":
                raise ValueError("run_already_bound")

    def receipt_source(self, actor, run):
        """After revocation the Host can still look up its stored receipt. No new device request."""
        row = self.db.execute("SELECT * FROM terminal_sources WHERE run=?", (run,)).fetchone()
        if not row or not self.devices.authority.same_person(actor, row["owner"]):
            raise ValueError("run_not_found")
        return row["device"]
