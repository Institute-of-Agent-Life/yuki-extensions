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


async def test_a_command_tells_a_start_under_way_from_a_run_and_from_a_lost_one(tmp_path, monkeypatch):
    """The journal has the command before there is a process, and still has it when nothing owns one any more."""
    journal = Journal(tmp_path / "journal.db", namespace="phases")
    reported = []

    async def emit(kind, event):
        reported.append((kind, event["run_id"]))

    terminal = local.LocalTerminal(tmp_path / "runs", journal, emit)
    prepare, held = local.process_arguments, threading.Event()

    def slowly(args):
        held.wait(20)
        return prepare(args)

    monkeypatch.setattr(local, "process_arguments", slowly)
    command = dict(type="command", id="run", run_id="run", resource="terminal", action="exec",
                   arguments=dict(command="sleep 30"))

    def phases():
        return terminal.original("run")["phase"], terminal.read("run")["phase"]

    assert journal.begin(command) is None
    launch = asyncio.create_task(terminal.execute(command))
    try:
        await asyncio.sleep(0.1)
        assert phases() == ("starting", "starting") and terminal.read("run")["reason"] != "process_owner_lost"
        held.set()
        await launch
        assert phases() == ("running", "running")
        assert terminal.original("other") == {"status": "not_found"}
        # The same journal under a Connector that owns no process.
        after = local.LocalTerminal(tmp_path / "runs", journal, emit)
        lost = after.read("run")
        assert (after.original("run")["phase"], lost["phase"], lost["reason"]) == ("lost", "lost", "process_owner_lost")
    finally:
        held.set()
        run = terminal.runs.get("run")
        if run is not None:
            await terminal.execute(dict(command, id="stop", action="cancel", arguments={}))
    assert reported == [("completed", "run")]
    # Its end is reported and not in the journal here: nothing observes it any more.
    assert terminal.original("run")["phase"] == "lost"
    journal.annotate("run", dict(status="cancelled", pending=False))
    assert phases() == ("ended", "ended")
