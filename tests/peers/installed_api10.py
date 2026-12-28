"""Validate public imports, lifecycle, grants and callbacks in an installed API 10 bundle."""
import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path
import sys


def offline(event, _args):
    if event in ("socket.getaddrinfo", "socket.connect", "subprocess.Popen"):
        raise RuntimeError("offline plugin probe attempted external I/O")


sys.addaudithook(offline)
base = Path(sys.argv[1])
sys.path.insert(0, str(base / "src"))
from pydantic import TypeAdapter
from api10_consumer import Consumer, revision
from yuki.plugin_host.approval import InMemoryApprovalStore
from yuki.plugin_host.extension_registry import ExtensionKind as Kind
from yuki.plugin_host.manifest import load_manifest
from yuki_plugin_sdk import DEFAULT_FEATURES, PLUGIN_API_VERSION
from yuki_plugin_sdk.errors import ManifestValidationError
from yuki_plugin_sdk.events import EventEnvelope, EventName
from yuki_plugin_sdk.models import CurrentMessage, JsonScalar, JsonValue, PromptStage
from yuki_plugin_sdk.observation import JsonObject
from yuki_plugin_sdk.permissions import PluginPermission
from yuki_plugin_sdk.testing import FakePluginContext


async def rejected(host, path, context, digest, error):
    before = {n for n in sys.modules if n.startswith("_yuki_plugin_")}
    try:
        async with host.running(path, context, digest):
            raise AssertionError("unapproved plugin started")
    except error:
        pass
    assert not host.registry.list()
    assert {n for n in sys.modules if n.startswith("_yuki_plugin_")} == before


async def exercise(path):
    manifest = load_manifest(path, yuki_version="4.2.1")
    digest = revision(path)
    context = FakePluginContext(manifest.id)
    host = Consumer(InMemoryApprovalStore())
    await rejected(host, path, context, digest, PermissionError)
    await host.approvals.approve(manifest, approved_by="fixture")
    await rejected(host, path, context, "0"*64, PermissionError)
    spec = path / "plugin.toml"
    original = spec.read_bytes()
    try:
        spec.write_bytes(original.replace(b'plugin_api = "10.0"', b'plugin_api = "9.9"'))
        await rejected(host, path, context, revision(path), ManifestValidationError)
        spec.write_bytes(original.replace(f'version = "{manifest.version}"'.encode(), b'version = "7.0.0"'))
        await rejected(host, path, context, revision(path), PermissionError)
    finally:
        spec.write_bytes(original)
    echo = manifest.id == "com.example.echo"
    async with host.running(path, context, digest) as registry:
        entries = registry.list(plugin_id=manifest.id)
        kinds = sorted(e.kind.value for e in entries)
        assert entries and all(e.approval_revision == manifest.manifest_hash for e in entries if e.kind == Kind.TOOL)
        if echo:
            def one(kind):
                item, = registry.list(kind=kind)
                return item.registration
            context.messages.current = CurrentMessage(
                native_message_id="msg", sender_user_id="local", scope_type="group", group_id="group",
                person_id="p", space_id="g", text="hello", received_at=datetime.now(UTC))
            for scope, ident, value in (("global", "", "Global"), ("user", "p", "User"), ("group", "g", "Group")):
                await context.config.set("prefix", value, scope_type=scope, scope_id=ident)
            tool = one(Kind.TOOL)
            answer = await tool.handler(tool.input_model.model_validate({"text": "hello"}))
            assert answer.model_dump() == {"text": "Group: hello", "invocation_count": 1}
            command = one(Kind.COMMAND)
            result = await command.handler(command.argument_model.model_validate({"text": "原文 echo"}))
            assert result.text == "原文 echo"
            assert one(Kind.PROMPT_FRAGMENT).stage is PromptStage.PLUGIN_CONTEXT
            payload = {"mixed": [0, True, None, {"body": ["text", 1.5]}]}
            assert TypeAdapter(JsonObject).validate_python(payload) == payload
            event = EventEnvelope(name=EventName.REPLY_SENT, payload=payload)
            assert EventEnvelope.model_validate_json(event.model_dump_json()).payload == payload
            await one(Kind.EVENT_HOOK).handler(event)
            for key in ("tool_calls", "reply_sent"):
                assert await context.storage.get("stats", key) == 1
        else:
            assert kinds == ["background_service", "command", "config_schema"]
    assert not host.registry.list() and not host.active
    async with host.running(path, context, digest):
        if echo:
            assert await context.config.get("prefix", scope_type="group", scope_id="g") == "Group"
    assert await host.approvals.revoke(manifest.id)
    await rejected(host, path, context, digest, PermissionError)
    return dict(id=manifest.id, registered=kinds, package_sha256=digest, approved_manifest=manifest.manifest_hash,
                refused=["unapproved", "wrong-package", "api9", "changed-version", "revoked"])


async def main():
    assert PLUGIN_API_VERSION == "10.0"
    types = {k.__name__: k.__module__ for k in (JsonScalar, JsonValue, JsonObject)}
    assert types == {"JsonScalar": "yuki_plugin_sdk.models", "JsonValue": "yuki_plugin_sdk.models",
                     "JsonObject": "yuki_plugin_sdk.observation"}
    assert all("score" not in event.value for event in EventName)
    assert all("score" not in item for item in DEFAULT_FEATURES)
    results = [await exercise(base / name) for name in ("examples/plugins/com.example.echo", "plugins/subscription-monitor")]
    print(json.dumps(dict(plugins=results, api=PLUGIN_API_VERSION, types=types, features=sorted(DEFAULT_FEATURES),
                          events=sorted(e.value for e in EventName), permissions=sorted(p.value for p in PluginPermission),
                          services="offline SDK context", runtime="installed Python API 10 consumer")))


asyncio.run(main())
