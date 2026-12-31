"""The actual setup binary and private adapters against isolated authority and installer fixtures."""
import argparse
import hashlib
import json
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
import sys
import uuid


def key():
    return str(uuid.uuid4())


def denied(error, function, *args, **kwargs):
    try:
        function(*args, **kwargs)
    except error:
        return
    raise AssertionError(f"{function.__name__} accepted an invalid operation")


class Host:
    original = 9
    actor = "owner"
    other = False
    private = True
    document = "safe body"

    def __init__(self):
        self.actions = []
        self.preferences = {}
        self.models = dict(revision=1, profiles={
            "main": {"model": "fixture", "capabilities": ["chat_agent"], "options": {"effort": ["low", "high"]}},
            "second": {"model": "fixture2", "capabilities": ["chat_agent"]},
            "subscription": {"subscription": True, "capabilities": ["image_generation"]}},
            routes={"chat_agent": ["main", "second"]},
            presets={"paint": {"model": "art", "image_edit_model": "edit", "capabilities": ["image_generation"]}})

    def principal(self, session):
        return dict(actor=self.actor, target=self.actor, operator=self.actor == "owner", entry="inbox",
                    work="work", generation=3, private=self.private, original=self.original, revision=6)

    def require_source(self, ctx, args):
        if args.get("event", 9) != 9 or ctx["actor"] != self.actor:
            raise PermissionError("source mismatch")

    def preview(self, ctx, name, args):
        return args

    def confirmation(self, ctx, identity):
        return dict(actor="other" if self.other else self.actor, entry="inbox", work="work",
                    event=10, confirms=identity)

    def public_document(self, ctx, url):
        return self.document

    def apply(self, ctx, name, args, operation):
        self.actions.append((name, args))
        if name == "/ai preference set":
            self.preferences[ctx["actor"]] = args["value"]
        if name == "/ai preference delete":
            self.preferences.pop(ctx["actor"], None)
        return {"status": "applied", "operation": operation}

    def read(self, ctx, name, args):
        return self.preferences.get(ctx["actor"])

    def review_public_text(self, ctx, purpose, body):
        if "private data" in body:
            raise ValueError("private material")

    def admin(self, session, method, path, body):
        return method, path

    def model_snapshot(self, ctx):
        return self.models

    def save_models(self, ctx, operation, revision, document, destination, source_event):
        assert revision == self.models["revision"]
        document["revision"] += 1
        self.models = document
        return document["revision"]

    def discover_ids(self, ctx, profile, revision):
        return [self.models["profiles"][profile]["model"]]

    def account_usage(self, ctx, profile):
        return {"physical_attempt": 8, "unknown": 1, "weekly": 0.2, "private": "hidden"}


def control(adapter, host):
    assert len(adapter.catalog["config"]) == 148
    for method, template in adapter.catalog["operations"]:
        import re
        params = {field: "item" for field in re.findall(r"\{(\w+)\}", template)}
        assert adapter.admin(None, method, template, params) == (method, template.format(**params))
    denied(ValueError, adapter.admin, None, "POST", "/control.memory.rebuild", {})
    denied(ValueError, adapter.admin, None, "GET", "/admin/v1/bindings/{identity}", {"identity": ".."})
    spec = {"key": "自动压缩", "value": 4096}
    policy, _ = adapter.authorize(None, "/ai admin config set", spec)
    assert policy["config"]["key"] == "context.compact_trigger_tokens"
    denied(PermissionError, adapter.authorize, None, "/ai admin config set", dict(spec, value=False))
    denied(PermissionError, adapter.authorize, None, "/ai admin config set",
           dict(spec, key="storage.protocol_total_max_bytes", scope="group"))
    host.actor = "member"
    denied(PermissionError, adapter.authorize, None, "/ai admin config set", spec)
    host.actor = "owner"
    for alias, target in adapter.catalog["aliases"].items():
        assert adapter.authorize(None, alias, {}) == adapter.authorize(None, target, {}), alias
    for alias in ("/ai on", "/ai off", "/ai admin operation <id>"):
        host.actor = "member"
        denied(PermissionError, adapter.authorize, None, alias, {})
        host.actor = "owner"
    host.original = None
    denied(PermissionError, adapter.authorize, None, "/ai on", {})
    host.original = 9
    command = "/ai admin person forget"
    op = key()
    preview = adapter.execute(None, command, {}, op)
    assert not host.actions
    host.other = True
    denied(PermissionError, adapter.execute, None, command, {}, op, preview["confirmation"])
    host.other = False
    assert adapter.execute(None, command, {}, op, preview["confirmation"])["status"] == "applied"
    assert adapter.execute(None, command, {}, op, preview["confirmation"])["operation"] == op
    assert len(host.actions) == 1
    denied(ValueError, adapter.execute, None, command, {"target": "another"}, op, preview["confirmation"])
    return {"catalog_settings": len(adapter.catalog["config"]), "admin_templates": len(adapter.catalog["operations"]),
            "applied_changes": len(host.actions)}


def personal(adapter, host):
    from manager.personal import Personal
    client = Personal(adapter, slots=1)
    host.actor = "member"
    denied(PermissionError, client.personal, None, "memory", "list", {"user": "other"}, key())
    client.personal(None, "preference", "set", {"value": "short"}, key())
    assert client.personal(None, "preference", "list", {}, key()) == "short"
    client.personal(None, "preference", "delete", {}, key())
    assert client.personal(None, "preference", "list", {}, key()) is None
    item = client.change(None, key(), "new", "summary", 0, purpose="report", body="text")
    assert not item["published"]
    denied(PermissionError, client.change, None, key(), "approve", "summary", 1)
    host.actor = "visitor"
    assert not client.visible(None)
    denied(LookupError, client.read, None, "summary")
    host.actor = "owner"
    client.change(None, key(), "approve", "summary", 1)
    denied(ValueError, client.change, None, key(), "new", "second", 0, purpose="test", body="two")
    assert client.export(None, "summary")["body"] == "text"
    host.actor = "member"
    client.change(None, key(), "edit", "summary", 1, body="new")
    denied(ValueError, client.change, None, key(), "edit", "summary", 1, body="stale")
    client.change(None, key(), "rollback", "summary", 2, rollback=1)
    assert client.read(None, "summary")["body"] == "text"
    client.change(None, key(), "retire", "summary", 3)
    assert not client.visible(None)
    client.change(None, key(), "restore", "summary", 3)
    assert client.visible(None)[0]["version"] == 3
    host.actor = "owner"
    source, op = "https://example.invalid/text", key()
    preview = client.install(None, source, op)
    assert preview["impact"]["source"] == source and preview["impact"]["document"] == host.document
    host.document = "changed"
    denied(PermissionError, client.install, None, source, op, preview["confirmation"])
    host.document = "safe body"
    assert client.install(None, source, op, preview["confirmation"])["status"] == "applied"
    return {"skill_revision": 3, "approved_import": True}


def models(host):
    from manager.models import Models
    client = Models(host)
    before = deepcopy(host.models)
    invalid = dict(task="image_generation", chain=["subscription"])
    denied(ValueError, client.apply, None, 1, key(), **invalid)
    denied(ValueError, client.apply, None, 1, key(), task="memory_extraction", chain=["main"])
    denied(ValueError, client.apply, None, 1, key(), task="chat_agent", chain=["main"], destination="main", effort="invalid")
    denied(PermissionError, client.apply, None, 1, key(), task="chat_agent", chain=["main"], destination="main", source_event=2)
    assert before == host.models
    assert client.apply(None, 1, key(), task="image_generation", chain=["paint"],
                        destination="paint", preset="paint", source_event=9) == 2
    assert client.inventory(None)["profiles"]["paint"]["image_edit_model"] == "edit"
    frozen = host.models
    assert client.apply(None, 2, key(), task="chat_agent", chain=["second", "main"],
                        destination="main", effort="high") == 3
    assert frozen["routes"]["chat_agent"] == ["main", "second"]
    assert client.inventory(None)["routes"]["image_generation"] == ["paint"]
    assert client.discover(None, "main") == ["fixture"]
    usage = client.usage(None, "main")
    assert usage["unknown"] == 1 and "private" not in usage
    host.private = False
    denied(PermissionError, client.inventory, None)
    return {"usage": usage, "revision": host.models["revision"], "paid_calls": 0}


class Installation:
    enabled = True
    mode = "ssh"
    voice = False
    missing = False
    unresolved = False
    lost = False

    def __init__(self, pin):
        self.pin, self.steps, self.history = pin, [], {}

    def trusted_manifest_digest(self):
        return self.pin

    def lock(self):
        return nullcontext()

    def current(self):
        return dict(enabled=self.enabled, mode=self.mode, superuser=True, purpose="deployment", version="4.2.0",
                    legacy_voice=self.voice, volumes=["persistent"], unresolved=self.unresolved,
                    device="local", workspace="workspace")

    def present_volumes(self):
        return [] if self.missing else ["persistent"]

    def lookup(self, operation):
        return self.history.get(operation)

    def claim(self, operation, device, digest):
        return device == "local" and digest == self.pin and operation not in self.history

    def quiesce(self):
        return nullcontext()

    def backup(self, operation, volumes):
        self.steps.append("backup")
        return volumes

    def verify_backup(self, backup):
        return backup == ["persistent"]

    def snapshot(self, operation):
        self.steps.append("snapshot")
        return "immutable"

    def upgrade(self, operation, release, digest, **kwargs):
        assert kwargs == dict(services=["bot", "manager"], snapshot="immutable", workspace="workspace",
                              clear_tmp=True, replay_commands=False)
        self.steps.append("upgrade")
        if self.lost:
            raise TimeoutError()

    def healthy(self, services):
        return True

    def record(self, operation, outcome):
        self.history[operation] = outcome
        return outcome


def updates(binary, folder):
    from manager.updates import Installer
    sys.path.insert(0, str(Path(__file__).parent))
    from deployment_bundle import release_files
    stage = folder / "release"
    stage.mkdir()
    files = ("install.sh", "install.ps1", "docker-compose.yml", "Yuki-4.2.1-Upgrade.md", ".env.example")
    for name in files:
        (folder / name).write_text("fixture " + name)
    for suffix in ("zip", "tar.gz"):
        (stage / f"yuki-4.2.1-deploy.{suffix}").write_bytes(b"archive fixture")
    meta = dict(version="4.2.1", revision="704dd0bb48d25cd2997aa7cb1deb61aa456221d8", pluginApi="10.0",
                apiRevision=21, schema="0187", connectorProtocol=5, minConnectorProtocol=5,
                packagedConnectorProtocol=5, connectorVersion="0.10.14")
    release_files(folder, stage, meta)
    host = Installation(hashlib.sha256((stage / "yuki-release.json").read_bytes()).hexdigest())
    installer = Installer(binary, host)
    for field, value, error in [("mode", "url", PermissionError), ("enabled", False, PermissionError),
                                 ("missing", True, ValueError), ("voice", True, ValueError),
                                 ("unresolved", True, RuntimeError)]:
        old = getattr(host, field)
        setattr(host, field, value)
        denied(error, installer.apply, key(), stage)
        setattr(host, field, old)
    assert not host.steps
    op = key()
    host.lost = True
    denied(TimeoutError, installer.apply, op, stage)
    assert installer.apply(op, stage) == "unknown"
    assert host.steps == ["backup", "snapshot", "upgrade"]
    (stage / "install.sh").write_text("drift")
    denied(ValueError, installer.apply, key(), stage)
    return {"fixture_steps": host.steps, "lost_receipt": host.lookup(op), "live_deploy": False}


def verify(root, output, cases, binary=None):
    output.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(root / "tools/yuki-setup"))
    sys.path.insert(0, str(root / "ci"))
    from manager.control import Management
    if binary is None:
        from package import build
        build(root, "yuki-setup", output / "packages")
        binary = output / "packages/yuki-setup"
    results = {}
    for case in cases:
        folder = output / case
        folder.mkdir()
        host = Host()
        adapter = Management(binary, folder, host)
        if case == "040":
            results[case] = updates(binary, folder)
        elif case == "039":
            results[case] = control(adapter, host)
        elif case == "048":
            results[case] = personal(adapter, host)
        elif case == "049":
            results[case] = models(host)
        else:
            raise ValueError(case)
    return {"checks": results, "binary": hashlib.sha256(Path(binary).read_bytes()).hexdigest(),
            "host": "fixture", "release": "fixture"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    options = parser.parse_args()
    result = verify(Path(__file__).resolve().parents[2], options.out, ("039", "040", "048", "049"), options.binary)
    (options.out / "manager.json").write_text(json.dumps(result, indent=2) + "\n")
