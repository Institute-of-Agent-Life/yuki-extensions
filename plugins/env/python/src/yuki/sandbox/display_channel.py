"""One-use display tickets. The Manager remains the sole authority for control."""
from collections.abc import Callable, Set
from dataclasses import dataclass
import secrets
import time

from yuki.client_api.rfb import RfbInputFilter
from yuki.sandbox.computer_control import ComputerControl
from yuki.sandbox.computer_keys import release_key


@dataclass(frozen=True)
class Principal:
    person_id: str
    device_id: str


class DisplayTickets:
    def __init__(self, control: ComputerControl, authorize: Callable[[Principal], Set[str] | None],
                 *, clock: Callable[[], float] = time.monotonic):
        self.control = control
        self.authorize = authorize
        self.clock = clock
        self._tickets: dict[str, tuple[float, Principal]] = {}

    def issue(self, principal: Principal) -> str:
        if "view" not in (self.authorize(principal) or ()):
            raise PermissionError("display_unavailable")
        now = self.clock()
        self._tickets = {key: item for key, item in self._tickets.items() if item[0] > now}
        ticket = secrets.token_urlsafe(32)
        self._tickets[ticket] = (now + 60, principal)
        return ticket

    def open(self, ticket: str) -> "DisplayChannel":
        saved = self._tickets.pop(ticket, None)
        if not saved or saved[0] <= self.clock() or "view" not in (self.authorize(saved[1]) or ()):
            raise PermissionError("display_unavailable")
        return DisplayChannel(self, saved[1])


class DisplayChannel:
    """Call refresh on authorization/control events and before forwarding screen data.
    Forward returned release bytes before closing the underlying RFB connection.
    """

    def __init__(self, tickets: DisplayTickets, principal: Principal):
        self.tickets = tickets
        self.principal = principal
        self.parser = RfbInputFilter()
        self.closed = False
        self.lease: str | None = None

    def _release(self) -> None:
        if not self.lease:
            return
        manager = self.tickets.control
        if manager.control().get("lease_id") == self.lease:
            manager.set(release_key(self.lease), {"action": "return", "lease_id": self.lease,
                                                "actor": {"system": True}})
        self.lease = None

    def refresh(self) -> bytes:
        if self.closed:
            return b""
        rights = self.tickets.authorize(self.principal) or ()
        if "view" not in rights:
            return self.close()
        current = self.tickets.control.control()
        holder = (current["holder"] == "human"
                  and current["device_id"] == self.principal.device_id
                  and current["person_id"] == self.principal.person_id)
        if holder and "input" in rights:
            self.lease = current["lease_id"]
        else:
            self._release()
        return self.parser.set_holder(self.lease is not None)

    def feed(self, data: bytes) -> bytes:
        released = self.refresh()
        return released if self.closed else released + self.parser.feed(data)

    def close(self) -> bytes:
        if self.closed:
            return b""
        self.closed = True
        self._release()
        return self.parser.close()
