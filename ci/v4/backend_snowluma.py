"""EXT-046: real Host with a disposable OneBot session and loopback RFB peer."""
from contextlib import contextmanager
import queue
import socketserver
import struct
import threading

from assembled_backend import check, key
from backend_lifecycle import wait
from backend_replays import record

LIFECYCLE = "/onebot/v11/snowluma/lifecycle-state"
WIRE = "/onebot/v11/snowluma/ws"
COMPUTER = "/client/v1/computer"
TICKETS = COMPUTER + "/snowluma/display-tickets"
DISPLAY = COMPUTER + "/display"
VERSION = b"RFB 003.008\n"
PRESS = b"\x04\x01" + bytes(5) + b"A"
RELEASE = b"\x04" + bytes(6) + b"A"
REFRESH = b"\x03" + bytes(9)


@contextmanager
def local_display(host):
    """The CORE-073 fixture vector is fixed. No real gateway or workstation is contacted."""
    results = queue.Queue()
    reject = threading.Event()

    class Peer(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(8)
            try:
                self.wfile.write(VERSION)
                check(self.rfile.read(12) == VERSION, "unexpected display version")
                self.wfile.write(b"\x02\x01\x02")
                check(self.rfile.read(1) == b"\x02", "the Host selected unsecured VNC")
                self.wfile.write(b"fixture-00000001")
                check(self.rfile.read(16) == bytes.fromhex("14675282fcb6e44cdedc3b25c1231fac"),
                      "wrong response to the CORE-073 test challenge")
                if reject.is_set():
                    self.wfile.write(b"\x00\x00\x00\x01")
                    results.put("rejected")
                    return
                self.wfile.write(bytes(4))
                check(self.rfile.read(1) == b"\x01", "display must be shared")
                first = self.rfile.read(1)
                if first == PRESS[:1]:
                    check(first + self.rfile.read(17) == PRESS + REFRESH, "controller input mismatch")
                    self.wfile.write(b"controller")
                    check(self.rfile.read(len(RELEASE)) == RELEASE, "pressed key survived revocation")
                    results.put("released")
                else:
                    check(first + self.rfile.read(9) == REFRESH, "read-only display sent a key")
                    self.wfile.write(b"viewer")
                    check(self.rfile.read(1) == b"", "unexpected input from passive viewer")
                    results.put("viewer closed")
            except (OSError, ValueError) as error:
                results.put(type(error).__name__)

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Peer) as server:
        worker = threading.Thread(target=server.serve_forever, args=(.05,), daemon=True)
        worker.start()
        try:
            host.env.update(SNOWLUMA_VNC_HOST="127.0.0.1", SNOWLUMA_VNC_PORT=str(server.server_address[1]),
                            SNOWLUMA_VNC_PASSWORD="fixture1")
            yield results, reject
        finally:
            server.shutdown()
            worker.join()


def screen(wire, expected):
    send, receive = wire

    def read(size):
        data = b""
        while len(data) < size:
            opcode, block = receive()
            check(opcode == 130 and block, "expected a binary QQ display frame")
            data += block
        return data

    check(read(12) == VERSION, "missing shared display")
    send(VERSION)
    check(read(2) == b"\x01\x01", "upstream authentication reached the viewer")
    send(b"\x01")
    check(read(4) == bytes(4), "viewer handshake failed")
    send(b"\x01" + PRESS[:3])
    send(PRESS[3:] + REFRESH)
    check(read(len(expected)) == expected, "input permission not applied")


def closed(wire):
    try:
        opcode, _ = wire[1](allow_eof=True)
    except ConnectionResetError:
        return
    check(opcode in (None, 136), "display sent data after rejection or revocation")


def display_checks(host, upgrade, person, token, visitor, state, results, reject):
    def issue(control=False):
        result = host.http(TICKETS, token, method="POST", query={"control": "true"} if control else None)
        check(result["ws_path"] == DISPLAY and result["expires_at"] and result["ticket"], "invalid ticket")
        return result["ticket"]

    def redeem(ticket, expected=101):
        return upgrade(host, DISPLAY, expected, ticket=ticket)

    host.http(TICKETS, visitor, method="POST", want=403, problem="forbidden")
    host.http(TICKETS, token, method="POST", query=dict(control="invalid"), want=422, problem="validation_error")
    record(host, TICKETS, error=422, problem="validation_error")
    check(host.http(COMPUTER, token)["snowluma_display"] is True, "QQ screen missing from overview")
    check(not state()["display_active"], "monitor reported a display before opening")
    control, competing, unused = issue(True), issue(True), issue()
    check(len({control, competing, unused}) == 3, "display tickets were reused")
    with redeem(control) as controller:
        screen(controller, b"controller")
        check(state()["display_active"], "monitor did not see controller")
        host.http(TICKETS, token, method="POST", query=dict(control="true"), want=409, problem="precondition_failed")
        record(host, TICKETS, error=409, problem="precondition_failed")
        for invalid in (control, competing):
            with redeem(invalid, 403):
                pass
        with redeem(issue()) as passive:
            screen(passive, b"viewer")
            host.op("person", "set-admin", person, "false")
            closed(controller)
            closed(passive)
            check({results.get(timeout=8) for _ in range(2)} == {"released", "viewer closed"},
                  "control keys or viewer connection survived revocation")
    wait(lambda: not state()["display_active"], "revoked display remained active")
    with redeem(unused, 403):
        pass
    host.op("person", "set-admin", person, "true")
    reject.set()
    with redeem(issue(True)) as wire:
        check(results.get(timeout=8) == "rejected", "reacquired controller did not reach fixture")
        closed(wire)
    wait(lambda: not state()["display_active"], "failed display remained active")
    record(host, TICKETS, alternative="single-use ticket, competing controller and revoked pending ticket rejected")
    return dict(controller="exclusive", viewer="refresh only", revoked="both closed, key released",
                upstream_rejected=True, monitor="active only during display")


def exercise(host, upgrade):
    person, other, credential = key(), key(), key()
    with host.running():
        for actor in (person, other):
            host.op("person", "create", actor)
        token, visitor = host.pair(person)["token"], host.pair(other)["token"]
        bot = host.op("account", "open", "qq", "isolated", "100", "1", "--start", "1")
    host.env.update(ONEBOT_ACCESS_TOKEN=credential, YUKI_QQ_FIXTURE=credential)
    host.config.write_text(host.base + f"""
[qq]
namespace="isolated"
designated_ingress="100"
[[qq.bots]]
self_id="100"
stage="{bot['assignment']}"
token_env="YUKI_QQ_FIXTURE"
""")

    def state():
        return host.http(LIFECYCLE, credential)

    with local_display(host) as (results, reject), host.running():
        host.op("person", "set-admin", person, "true")
        host.http(LIFECYCLE, token, want=401)
        check(not state()["connected"], "unattached gateway reported connected")
        with upgrade(host, WIRE, 101, token=credential, self_id="100") as (send, _):
            wait(lambda: state()["good"], "gateway did not register")
            for path in (WIRE, WIRE + "/"):
                with upgrade(host, path, 101, token=credential, self_id="100") as (_, receive):
                    op, data = receive()
                    check(op == 136 and data == struct.pack(">H", 1008) + b"provider_conflict",
                          "duplicate displaced the active gateway")
            for online in (False, True):
                send(dict(post_type="meta_event", meta_event_type="heartbeat", self_id=100, interval=30000,
                          status=dict(online=online, good=online)))
                wait(lambda: state()["online"] is online, "heartbeat did not update monitor")
                current = state()
                check(current["connected"] and current["good"] is online, "heartbeat changed the wrong state")
            screen_result = display_checks(host, upgrade, person, token, visitor, state, results, reject)
        wait(lambda: not state()["connected"], "gateway disconnection not observed")
        with upgrade(host, WIRE + "/", 101, token=credential, self_id="100"):
            wait(lambda: state()["good"], "gateway did not reconnect with alternate path")
        wait(lambda: not state()["connected"], "reconnected gateway survived close")
        host.op("person", "set-admin", person, "false")
    return dict(simulation="loopback OneBot and VNC peers; no external service",
                lifecycle="offline, online, heartbeat loss, recovery, disconnect, reconnect",
                display=screen_result, authenticated_paths=[WIRE, WIRE + "/"])
