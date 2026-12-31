import asyncio
from dataclasses import replace
import threading
from types import SimpleNamespace

import pytest
from yuki_agent_connector import terminal as local
from yuki_agent_connector.journal import Journal
from yuki_local_agent.computer import ComputerAccess, FileRoute
from yuki_local_agent.devices import Binding, Devices
from yuki_local_agent.wire import Catalog


async def test_no_agent_needed_and_every_use_is_checked(tmp_path):
    binding = Binding("computer", "installation", "service", "owner")
    authority = SimpleNamespace(
        current=lambda identity: identity == binding,
        same_person=lambda left, right: left == right,
        allow_inbox=lambda actor, device, person: person == "viewer",
    )
    devices = Devices(tmp_path / "devices.db", authority)
    hello = dict(type="hello", protocol_version=5, device_id="computer", instances=[],
                 device_capabilities=dict(full_access=True, receive_files=True, fetch_files=True))

    class Socket:
        async def close(self, **kwargs):
            pass

    try:
        conn = await devices.attach(binding, Socket(), hello)
        access = ComputerAccess(devices)
        access.share("owner", "computer", "viewer", "share")
        original = FileRoute("computer", "fetch_files", "viewer", "share", "other/notes.txt")
        access.check_file("incoming", original)
        access.check_file("incoming", original)
        with pytest.raises(ValueError, match="transfer_target_mismatch"):
            access.check_file("incoming", replace(original, path="other/report.txt"))
        with pytest.raises(ValueError, match="outside_received_folder"):
            access.check_file("another", replace(original, path="../private"))
        for actor in ("viewer", "admin", "agent"):
            with pytest.raises(PermissionError):
                access.terminal(actor, "computer", "run", "exec")
        access.terminal("owner", "computer", "run", "exec")
        with pytest.raises(ValueError, match="run_already_bound"):
            access.terminal("owner", "computer", "run", "exec")
        with pytest.raises(ValueError, match="run_not_found"):
            access.terminal("owner", "computer", "unknown", "read")
        access.revoke("owner", "share", "revoke")
        with pytest.raises(PermissionError, match="share_unavailable"):
            access.check_file("incoming", original)
        access.share("owner", "computer", "viewer", "again")
        catalog = dict(type="catalog", instances=[], device_capabilities=dict(full_access=False, fetch_files=True))
        devices.update(conn, Catalog.parse("computer", catalog, hello=False), catalog)
        with pytest.raises(PermissionError, match="device_capability_unavailable"):
            access.check_file("next", replace(original, share="again"))
        with pytest.raises(PermissionError, match="full_access_required"):
            access.terminal("owner", "computer", "run", "input")
        for action in ("read", "cancel"):
            access.terminal("owner", "computer", "run", action)
        await devices.revoke("owner", "computer", "withdraw")
        assert access.receipt_source("owner", "run") == "computer"
        with pytest.raises(PermissionError):
            access.terminal("owner", "computer", "run", "read")
    finally:
        devices.db.close()


async def test_the_words_the_host_reads_of_a_slow_start_and_a_lost_observation(tmp_path, monkeypatch):
    """The released Connector's own answers; the Host's scenes (CORE-063) repeat them word for word."""
    journal = Journal(tmp_path / "journal.db", namespace="words")

    async def broken(kind, event):
        raise RuntimeError("the end could not be stored")

    terminal = local.LocalTerminal(tmp_path / "runs", journal, broken)
    prepare, held = local.process_arguments, threading.Event()

    def slowly(args):
        held.wait(20)
        return prepare(args)

    monkeypatch.setattr(local, "process_arguments", slowly)
    command = dict(type="command", id="run", run_id="run", resource="terminal", action="exec",
                   arguments=dict(command="exit 0"))

    def words(receipt):
        return receipt["status"], receipt.get("reason"), receipt["pending"]

    assert journal.begin(command) is None
    launch = asyncio.create_task(terminal.execute(command))
    try:
        await asyncio.sleep(0.1)
        assert words(journal.operation("run")) == ("unknown", "original_dispatch_not_confirmed", True)
        assert words(terminal.read("run", 0)) == ("unknown", "process_owner_lost", True)
        held.set()
        journal.complete("run", dict(type="response", id="run", result=await launch))
        await asyncio.wait_for(terminal.runs["run"].done.wait(), 20)
        await asyncio.sleep(0.1)
        lost = ("unknown", "terminal_observation_lost", True)
        assert words(journal.operation("run")) == words(terminal.read("run", 0)) == lost
    finally:
        held.set()
        await asyncio.gather(launch, return_exceptions=True)
