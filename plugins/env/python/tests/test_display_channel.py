"""Ticket expiry, distinct screen and input rights, transfer without a UI event."""
from struct import pack

import pytest

from tests.unit.test_computer_control import actor, manager_at, set_control
from yuki.sandbox.display_channel import DisplayTickets, Principal

HANDSHAKE = b"RFB 003.008\n\x01\x01"
DOWN = pack(">BBHI", 4, 1, 0, 65)
UP = pack(">BBHI", 4, 0, 0, 65)


def who(user):
    return Principal(user["person_id"], user["device_id"])


async def test_expiration_replay_and_observer(tmp_path):
    manager = manager_at(tmp_path)
    try:
        user = actor()
        clock = [100]
        grants = {"receive"}
        tickets = DisplayTickets(manager.computer, lambda _: grants, clock=lambda: clock[0])
        with pytest.raises(PermissionError):
            tickets.issue(who(user))
        grants.add("view")
        key = tickets.issue(who(user))
        clock[0] += 60
        with pytest.raises(PermissionError):
            tickets.open(key)
        key = tickets.issue(who(user))
        grants.remove("view")
        with pytest.raises(PermissionError):
            tickets.open(key)
        grants.add("view")
        with pytest.raises(PermissionError):
            tickets.open(key)
        key = tickets.issue(who(user))
        viewer = tickets.open(key)
        with pytest.raises(PermissionError):
            tickets.open(key)
        assert viewer.feed(HANDSHAKE + DOWN) == HANDSHAKE
        assert viewer.feed(pack(">BBHH", 5, 1, 20, 20)) == b""
        assert not viewer.closed
        grants.clear()
        assert viewer.refresh() == b""
        assert viewer.closed
    finally:
        await manager.close()


async def test_lease_transfer_revoke_and_disconnect(tmp_path):
    manager = manager_at(tmp_path)
    try:
        first, second = actor(), actor()
        grants = {who(first): {"view", "input"}, who(second): {"view", "input"}}
        tickets = DisplayTickets(manager.computer, grants.get)
        lease = set_control(manager, "take", first)["control"]["lease_id"]
        a = tickets.open(tickets.issue(who(first)))
        b = tickets.open(tickets.issue(who(second)))
        assert a.feed(HANDSHAKE + DOWN) == HANDSHAKE + DOWN
        assert b.feed(HANDSHAKE + DOWN) == HANDSHAKE
        assert set_control(manager, "agent_acquire", {"request_id": "test"})["error"] == "control_held"
        set_control(manager, "transfer", second, lease)
        assert a.feed(DOWN) == UP
        assert a.close() == b""
        assert b.feed(DOWN) == DOWN
        grants[who(second)].remove("input")
        assert b.feed(DOWN) == UP
        assert not b.closed
        assert manager.computer.control() == {"holder": "none"}
        grants[who(second)].add("input")
        set_control(manager, "take", second)
        assert b.feed(DOWN) == DOWN
        assert b.close() == UP
        assert manager.computer.control() == {"holder": "none"}
        assert b.feed(DOWN) == b""
    finally:
        await manager.close()
