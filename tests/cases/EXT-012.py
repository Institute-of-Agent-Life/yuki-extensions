"""Exercise the Python delegate policy against a real local device ledger and isolated Host decisions."""
import asyncio
from pathlib import Path
import sys
import tempfile

sys.path[:0] = [str(Path(__file__).resolve().parents[2] / name)
                for name in ("ci/v4", "plugins/local-agent/python")]
from case_kit import held_slot, write
from yuki_local_agent.delegation import Delegations
from yuki_local_agent.devices import Binding, Devices


class Authority:
    binding = Binding("device", "installation", "service", "owner")

    def current(self, device):
        return self.binding == device

    def same_person(self, a, b):
        return a == b

    def allow_share(self, actor, instance, person, action):
        return actor == "owner" and person == "guest" and action == "prompt"

    def session_visible(self, actor, instance, session):
        return session in ("session", "owner-only") and (actor == "owner" or session != "owner-only")


async def fixture(path):
    authority = Authority()
    devices = Devices(path, authority)
    hello = dict(type="hello", protocol_version=5, device_id="device",
                 instances=[dict(id="local", driver="acp", label="Agent",
                                 capabilities=["watch", "detach", "prompt", "scope", "model"])])
    await devices.attach(authority.binding, None, hello)
    instance = devices.catalog("owner")["instances"][0]["id"]
    devices.share("owner", instance, "guest", "prompt", "grant")
    return Delegations(devices), instance


def refused(call, code):
    try:
        call()
    except (PermissionError, ValueError) as exc:
        assert str(exc) == code, (exc, code)
    else:
        raise AssertionError("accepted " + code)


async def verify(output, db):
    delegates, instance = await fixture(db)
    try:
        base = {"agent": instance, "device": "device"}
        limited = dict(write_paths=["/project"], commands=["build"], network=False)
        original = dict(base, scope=limited, model="fixture")
        selected = delegates.begin("first", "parent", "owner", original)
        assert selected["model_scope"] == "main"
        delegates.record("first", session="session", accepted=True, model="accepted", observed="observed")
        assert delegates.begin("first", "parent", "owner", original) == selected

        def resume(**extra):
            return delegates.begin("shared", "parent", "guest", {**base, **extra}, relationship="takeover",
                                   session="session", grant_key="grant")

        refused(lambda: resume(model_scope="all"), "invalid_model_selection")
        refused(lambda: resume(model="fixture", model_scope="all"), "model_scope_unsupported")
        refused(lambda: resume(scope={"network": True}), "session_scope_exceeds")
        refused(lambda: resume(scope={"commands": ["publish"]}), "session_scope_exceeds")
        refused(lambda: resume(scope={"write_paths": ["/project/../other"]}), "invalid_scope")
        narrowed = resume(scope={"write_paths": ["/project/docs"]})
        assert narrowed["scope"] == {**limited, "write_paths": ["/project/docs"]}
        delegates.record("shared", session="session", accepted=True)
        assert delegates.latest(instance, "session") == narrowed["scope"]
        delegates.ask("shared", "p", "permission", "approval")
        delegates.ask("shared", "q", "question", "question" * 10000)
        assert len(delegates.waiting("guest")[0]["summary"]) == 200
        assert delegates.waiting("owner")[0]["kind"] == "permission"
        refused(lambda: delegates.answer("guest", "shared", "p", "wrong"), "wrong_recipient_or_answered")
        assert delegates.answer("owner", "shared", "p", "one") == 1
        assert delegates.answer("guest", "shared", "q", "two") == 0
        delegates.devices.unshare("owner", "grant", "revoke")
        refused(lambda: delegates.authorize("shared", "prompt"), "no_current_grant")
        delegates.begin("watch", "observer", "owner", base, relationship="observe", session="owner-only")
        for action in ("respond", "cancel", "queue", "prompt"):
            refused(lambda: delegates.authorize("watch", action), "observe_only")
        for action in ("watch", "detach"):
            delegates.authorize("watch", action)
        delegates.cancel("first")
        assert not delegates.load("first")["stopped"]
        delegates.cancel("first", confirmed=True)
        assert delegates.load("first")["stopped"]
        write(output, "native-operations.json", dict(operation="first", requested=selected["model"],
              accepted=delegates.load("first")["model"], observed=delegates.load("first")["observed"],
              scope="policy and stored fixture receipts only", live=False), [])
        write(output, "share-scope-revocation.json", dict(narrowed=narrowed["scope"], after_revoke="refused",
              allowed_observation=["watch", "detach"]), [])
    finally:
        delegates.db.close()


def run(root, output):
    if not __debug__:
        raise RuntimeError("acceptance needs assertions")
    slot = held_slot(root, "EXT-012")
    with tempfile.TemporaryDirectory() as temp:
        asyncio.run(verify(output, Path(temp) / "policy.db"))
    return "delegation.json", dict(slot=slot, scope="offline policy only", pending=["live native checks", "Host work"])
