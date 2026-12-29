"""Installer-side update coordination. Only the pinned local or SSH adapter performs effects."""
import json
import subprocess
from pathlib import Path


class Installer:
    def __init__(self, binary, installation):
        self.binary = Path(binary).resolve(strict=True)
        self.installation = installation

    def _verify(self, release):
        pin = self.installation.trusted_manifest_digest()
        result = subprocess.run([self.binary, "verify-release", str(release), pin],
                                capture_output=True, timeout=60)
        if result.returncode:
            raise ValueError("unverified release")
        return json.loads(result.stdout)

    def apply(self, operation, release):
        manager = self.installation
        with manager.lock():
            state = manager.current()
            if (not state["enabled"] or state["mode"] not in ("local", "ssh")
                    or not state["superuser"] or state["purpose"] != "deployment"):
                raise PermissionError("managed deployment requires explicit owner approval")
            if previous := manager.lookup(operation):
                return previous
            if state["unresolved"]:
                raise RuntimeError("reconcile the original installation first")
            verified = self._verify(release)
            if state["version"] != "4.2.0" or state["legacy_voice"]:
                raise ValueError("unsupported predecessor or voice settings")
            if not state["volumes"] or set(state["volumes"]) != set(manager.present_volumes()):
                raise ValueError("volume inventory changed")
            if not manager.claim(operation, state["device"], verified["digest"]):
                raise PermissionError("missing, expired or previously claimed update")
            # Mark the operation before stopping anything. Lost responses never become retries.
            try:
                with manager.quiesce():
                    backup = manager.backup(operation, state["volumes"])
                    if not manager.verify_backup(backup):
                        raise RuntimeError("incomplete backup")
                    snapshot = manager.snapshot(operation)
                    if not snapshot:
                        raise RuntimeError("missing sandbox snapshot")
                    # The adapter consumes verified bytes under the same installation lock.
                    manager.upgrade(operation, release, verified["digest"], services=verified["services"],
                                    snapshot=snapshot, workspace=state["workspace"],
                                    clear_tmp=True, replay_commands=False)
                outcome = "succeeded" if manager.healthy(verified["services"]) else "failed"
            except Exception:
                manager.record(operation, "unknown")
                raise
            return manager.record(operation, outcome)

    def restore_isolated(self, operation, backup, destination):
        manager = self.installation
        with manager.lock():
            state = manager.current()
            if (not state["enabled"] or not state["superuser"] or state["mode"] not in ("local", "ssh")
                    or not manager.isolated(destination) or not manager.verify_backup(backup)):
                raise PermissionError("restore requires an isolated destination and verified backup")
            if previous := manager.lookup(operation):
                return previous
            if not manager.claim_restore(operation, backup, destination):
                raise PermissionError("restore approval missing")
            with manager.quiesce():
                current = manager.backup(operation, state["volumes"])
                if not manager.verify_backup(current):
                    raise RuntimeError("incomplete current backup")
                manager.restore(backup, destination, connect=False, replay_commands=False)
            return manager.record(operation, "succeeded")
