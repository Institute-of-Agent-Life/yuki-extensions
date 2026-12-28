"""Lifecycle for trusted local API 10 packages, with revision-bound approvals."""
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
import sys

from yuki.plugin_host.approval import PluginApprovalService
from yuki.plugin_host.extension_registry import ExtensionRegistry
from yuki.plugin_host.loader import PluginLoader
from yuki.plugin_host.manifest import load_manifest


def revision(folder: Path) -> str:
    digest = sha256()
    for path in sorted(folder.rglob("*")):
        if path.is_symlink() or path.name == "__pycache__":
            raise ValueError("unreviewed plugin content")
        if path.is_file():
            digest.update(path.relative_to(folder).as_posix().encode() + b"\0")
            digest.update(sha256(path.read_bytes()).digest())
    return digest.hexdigest()


class Consumer:
    """Serial trusted-package runner. The Host supplies a context limited to approved grants."""

    def __init__(self, store):
        self.store = store
        self.approvals = PluginApprovalService(store)
        self.registry = ExtensionRegistry()
        self.loader = PluginLoader()
        self.active = set()

    @asynccontextmanager
    async def running(self, folder, context, approved_revision):
        manifest = load_manifest(folder, yuki_version="4.2.1")
        ident = manifest.id
        approved = await self.store.get(ident)
        if (not approved or approved.manifest_hash != manifest.manifest_hash
                or context.plugin_id != ident or revision(folder) != approved_revision):
            raise PermissionError("plugin approval required")
        if ident in self.active:
            raise RuntimeError("plugin already active")
        self.active.add(ident)
        try:
            plugin = self.loader.load(folder, manifest)
            try:
                registrar = self.registry.registrar(ident, approved.approved_permissions,
                                                    approval_revision=manifest.manifest_hash)
                await plugin.instance.register(registrar)
                try:
                    await plugin.instance.start(context)
                    yield self.registry
                finally:
                    await plugin.instance.stop()
            finally:
                self.registry.remove_plugin(ident)
                self.loader.unload(plugin)
                for name in tuple(sys.modules):
                    if name.startswith(plugin.module_name + "."):
                        sys.modules.pop(name, None)
        finally:
            self.active.discard(ident)
