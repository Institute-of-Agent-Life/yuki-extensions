"""Drive two independent SDK processes over stdio and record observed frames. stdout carries frames only: a line
that is not a JSON-RPC frame, before the handshake or after it, fails the wire. stderr carries the consumer's
agreement receipt as one line of its own, {"id": ..., "accepted": ...}, and any diagnostics beside it.

Each side runs in a process group of its own, which the wire ends, with anything the side started in it, before it
returns or raises; a side that leaves a process running in its group once it exits fails the wire. Each side's
stderr is read from the moment it starts, so diagnostics of any length never stall it."""
import asyncio
import copy
import json
import os
import signal
import subprocess
import time

KEEP = 1 << 16  # the diagnostics kept of a side's stderr, its last bytes


class Stderr:
    """A side's stderr, read as it is written until it closes: agreement receipts, lines that are {"id", "accepted"}
    and nothing else, are counted and the first two kept whole; every other line is kept only within the last KEEP
    bytes of diagnostics."""

    def __init__(self, stream):
        self.receipts, self.count, self.tail = [], 0, bytearray()
        self.done = asyncio.ensure_future(self._read(stream))

    async def _read(self, stream):
        # cut: the line read so far began in a diagnostic already kept, so its rest, up to its newline, is that
        # diagnostic's too and never a line of its own.
        line, cut = bytearray(), False
        while chunk := await stream.read(KEEP):
            line += chunk
            *lines, rest = line.split(b"\n")
            for whole in lines:
                if cut:
                    self._keep(bytes(whole) + b"\n")
                    cut = False
                else:
                    self._line(bytes(whole))
            line = bytearray(rest)
            if len(line) > KEEP:  # far longer than any receipt: a diagnostic, kept as its tail
                self._keep(bytes(line))
                line, cut = bytearray(), True
        if line:
            self._keep(bytes(line)) if cut else self._line(bytes(line))

    def _line(self, raw):
        try:
            value = json.loads(raw)
        except ValueError:
            value = None
        if isinstance(value, dict) and set(value) == {"id", "accepted"}:
            self.count += 1
            if len(self.receipts) < 2:
                self.receipts.append(value)
        elif raw.strip():
            self._keep(raw + b"\n")

    def _keep(self, raw):
        self.tail += raw
        del self.tail[:-KEEP]

    async def text(self):
        await self.done
        return self.tail.decode(errors="replace")


async def start(command, cwd, env, started=None):
    """A side started in a process group of its own, its stderr read from that moment: (process, Stderr). started,
    when given, is the owner's list of the process groups it has not seen empty; the side's group joins it."""
    process = await asyncio.create_subprocess_exec(
        *map(str, command), cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, start_new_session=True)
    if started is not None:
        started.append(process.pid)
    return process, Stderr(process.stderr)


class Unconfirmed(RuntimeError):
    """A process group killpg still finds, whose processes the process table, which cannot be read, cannot show."""


def group_alive(pgid):
    """Whether process group pgid still holds a process that runs. A process that exited and waits to be reaped
    keeps the group's ID and runs nothing; Linux signals such a group and macOS refuses with EPERM, so a group
    killpg still finds is read in the process table. Raises Unconfirmed when that table cannot be read: neither
    answer would be known."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    try:
        table = subprocess.run(["ps", "-A", "-o", "pgid=,stat="], capture_output=True, text=True)
    except OSError as error:
        raise Unconfirmed(f"process group {pgid}: the process table cannot be read: {error}") from None
    rows = [line.split() for line in table.stdout.splitlines() if line.strip()]
    if table.returncode != 0 or not rows:
        raise Unconfirmed(f"process group {pgid}: the process table cannot be read: ps exited {table.returncode}: "
                          f"{table.stderr.strip()[-300:]}")
    return any(len(row) == 2 and row[0] == str(pgid) and not row[1].startswith("Z") for row in rows)


def unconfirmed_alive(pgid):
    """group_alive(pgid), where a group whose end cannot be confirmed counts as alive."""
    try:
        return group_alive(pgid)
    except Unconfirmed:
        return True


async def exited(process):
    """The side's exit code once it exits. Process.wait() also waits for its pipes to close, which a process it left
    running holds open."""
    while process.returncode is None:
        await asyncio.sleep(0.02)
    return process.returncode


async def left_running(processes, grace=2.0):
    """The sides, already exited, whose process group still holds a process once grace seconds have passed."""
    deadline = time.monotonic() + grace
    while (left := [label for label, process in processes.items() if unconfirmed_alive(process.pid)]) and \
            time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    return left


async def end(process):
    """Ends process's group, the side and whatever it started there, and waits until none of it is left. While any
    member lives the group keeps its ID, so the signal reaches this side's group. A group the process table cannot
    show is signalled and waited out all the same, until killpg no longer finds it; Unconfirmed if it still does."""
    deadline = time.monotonic() + 10
    while True:
        try:
            if not group_alive(process.pid):
                break
            why = RuntimeError(f"process group {process.pid} is still running after SIGKILL")
        except Unconfirmed as error:
            why = error
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            break
        except PermissionError:
            pass  # group_alive decides
        if time.monotonic() > deadline:
            raise why
        await asyncio.sleep(0.02)
    await exited(process)


async def end_all(processes, streams=(), started=None):
    """end() for every side, each tried whatever another's did, each group taken from started once it is gone;
    then their stderr readers stopped. A group not seen gone stays in started, and every one is named."""
    problems = []
    for process in processes:
        try:
            await end(process)
        except Exception as error:  # whatever kept this side's end from being seen, the next side is still ended
            problems.append(error)
            continue
        if started is not None and process.pid in started:
            started.remove(process.pid)
    for stream in streams:
        stream.done.cancel()
    if len(problems) == 1:
        raise problems[0]
    if problems:
        raise RuntimeError("; ".join(f"{type(p).__name__}: {p}" for p in problems))


async def crosswire(consumer_argv, host_argv, cwd, binding, index, errors, env, optional=("ext002.optional",),
                    inspect=None, started=None):
    """optional: the optional features the consumer offers. inspect, when given, gets each side's process ID once
    both have sent their first frame, and may refuse the run by raising. started, when given, is the owner's list of
    process groups, as start() takes it."""
    processes, stderr = {}, {}
    transcript = []

    async def read(sender):
        line = await processes[sender].stdout.readline()
        if not line:
            raise RuntimeError(f"{sender} exited before sending its frame")
        text = line.decode(errors="replace").rstrip("\r\n")
        transcript.append({"from": sender, "line": text})
        try:
            frame = json.loads(line)
        except ValueError:
            frame = None
        if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
            raise RuntimeError(f"{sender} wrote a line on stdout that is not a JSON-RPC frame: {text[:200]!r}")
        return frame

    async def send(target, frame, origin):
        line = json.dumps(frame, ensure_ascii=False, separators=(",", ":"))
        transcript.append({"to": target, "origin": origin, "line": line})
        processes[target].stdin.write(line.encode() + b"\n")
        await processes[target].stdin.drain()

    try:
        for label, command in (("consumer", consumer_argv), ("producer_peer", host_argv)):
            processes[label], stderr[label] = await start(command, cwd, env, started)
        inbound = await read("producer_peer")
        outbound = await read("consumer")
        if inspect is not None:
            inspect({label: process.pid for label, process in processes.items()})
        if inbound["id"] != outbound["id"] or {inbound["method"], outbound["method"]} != {"initialize"}:
            raise AssertionError("expected interleaved initialize requests with the same RPC id")
        # The first responses travel while the other direction still has an outstanding request.
        await send("consumer", inbound, "producer_peer")
        await send("producer_peer", outbound, "consumer")
        consumer_reply = await read("consumer")
        host_reply = await read("producer_peer")
        await send("consumer", host_reply, "producer_peer")
        await send("producer_peer", consumer_reply, "consumer")

        agreed = host_reply["result"]
        assert consumer_reply == host_reply and host_reply["id"] == inbound["id"]
        assert agreed["namespace"] == binding["namespace"] and agreed["grants"] == binding["grants"]
        assert agreed["features"] == ["initialize"] and agreed["extension_points"] == []
        assert agreed["schema_revision"] == index["schema_revision"]
        assert agreed["manifest_revision"] == binding["manifest_revision"]
        assert agreed["version"] == {"major": 1, "minor": 0}
        assert agreed["method_revisions"] == [{"name": "initialize", "revision": index["methods"]["initialize"]["revision"]}]
        assert outbound["params"]["optional_features"] == list(optional)

        outcomes = {}
        for target in processes:
            cases = {}
            for reason in ["method_not_found", "unsupported_version", "missing_feature", "manifest_mismatch",
                           "duplicate_declaration", "optional_fields"]:
                request = copy.deepcopy(outbound)
                request["id"] = "test-" + reason
                params = request["params"]
                if reason == "method_not_found":
                    request["method"] = "ext002.undeclared"
                elif reason == "unsupported_version":
                    params["versions"] = {"min": {"major": 9, "minor": 0}, "max": {"major": 9, "minor": 0}}
                elif reason == "missing_feature":
                    params["required_features"].append("ext002.unavailable")
                elif reason == "manifest_mismatch":
                    params["manifest_revision"] += "-replaced"
                elif reason == "duplicate_declaration":
                    params["declarations"] = [{"kind": "tool", "name": "fixture", "revision": 1}] * 2
                else:
                    # Unknown fields cannot redefine the binding or grant new capabilities.
                    params.update(namespace="foreign", grants=["admin"], future_optional=True)
                    params.pop("optional_features")
                await send(target, request, "fault-probe" if reason != "optional_fields" else "optional-probe")
                response = await read(target)
                assert response["id"] == request["id"]
                if reason == "optional_fields":
                    assert response["result"] == agreed
                else:
                    assert response["error"] == {"code": errors[reason], "message": reason}
                cases[reason] = response
            outcomes[target] = cases
        for proc in processes.values():
            proc.stdin.close()
        codes = {label: await exited(proc) for label, proc in processes.items()}
        # Before any read that waits for a pipe to close: a process left in the group may hold it open.
        if left := await left_running(processes):
            raise RuntimeError(f"{' and '.join(left)} left a process running in its process group once it exited")
        for label, code in codes.items():
            if code != 0:
                raise RuntimeError("peer failed: " + await stderr[label].text())
        for label, proc in processes.items():
            rest = (await proc.stdout.read()).decode(errors="replace").strip()
            if rest:
                raise RuntimeError(f"{label} wrote a line on stdout that is not a JSON-RPC frame after its last "
                                   f"frame: {rest[:200]!r}")
        diagnostics = (await stderr["consumer"].text()).splitlines()
        receipts = stderr["consumer"]
        if receipts.count != 1:
            raise RuntimeError(f"the consumer wrote {receipts.count} agreement receipts on stderr, not one")
        accepted = receipts.receipts[0]
        assert accepted == {"id": outbound["id"], "accepted": agreed}
        found = {"transcript": transcript, "consumer_receipt": accepted, "faults": outcomes,
                 "producer_peer_exit_code": processes["producer_peer"].returncode}
        return dict(found, consumer_diagnostics=diagnostics[-20:]) if diagnostics else found
    finally:
        await end_all(processes.values(), stderr.values(), started)
