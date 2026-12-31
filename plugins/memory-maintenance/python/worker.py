"""Host-bound stdio worker. Input files contain selectors, never provider credentials."""
from contextlib import closing
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import queue
import re
import sqlite3
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from receipts import Ledger, require
from workflow import encode


# A Host with this grant has the plugin keep the memory by itself. What does that work is read only then.
AUTOMATIC = "maintenance.upkeep.next"


def send(**fields):
    print(encode(dict(jsonrpc="2.0", **fields)), flush=True)


def read_frames(inbox):
    try:
        while raw := sys.stdin.buffer.readline(1048577):
            if not raw.endswith(b"\n") or len(raw) > 1048576:
                break
            frame = json.loads(raw)
            if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
                break
            inbox.put(frame)
    finally:
        inbox.put(None)


class Host:
    def __init__(self):
        self.inbox = queue.Queue(16)
        self.sequence = 0
        self.abandoned = set()
        self.methods = set()
        threading.Thread(target=read_frames, args=(self.inbox,), daemon=True).start()
        binding = json.loads(os.environ["YUKI_PLUGIN_BINDING"])
        require(not binding["declarations"] and "forget.owner" in binding["grants"], "invalid binding")
        version = dict(major=1, minor=0)
        accepted = self.call("initialize", dict(versions=dict(min=version, max=version),
            required_features=["initialize"], optional_features=[], declarations=[],
            manifest_revision=binding["manifest_revision"]))
        require(accepted["version"] == version and accepted["schema_revision"] == 1 and
                accepted["host_schema_revision"] == 2 and accepted["namespace"] == binding["namespace"]
                and accepted["manifest_revision"] == binding["manifest_revision"] and
                set(accepted["grants"]) == set(binding["grants"]), "different installation")
        self.methods = {m["name"] for m in accepted["method_revisions"] if m["revision"] == 1}

    def receive(self, timeout):
        frame = self.inbox.get(timeout=timeout)
        if frame is None:
            raise EOFError
        if "method" in frame:
            if frame["method"] == "forget.request" and "forget.request" in self.methods:
                raise Erasure(frame)
            send(id=frame["id"], error=dict(code=-32601, message="operator jobs only"))
            return None
        if frame["id"] in self.abandoned:
            self.abandoned.remove(frame["id"])
            return None
        return frame

    def call(self, method, params, patience=180):
        require(method == "initialize" or method in self.methods, "method not granted")
        self.sequence += 1
        send(id=self.sequence, method=method, params=params)
        try:
            while (frame := self.receive(patience)) is None:
                pass
        except Erasure:
            # The answer still comes, after the erasure is acknowledged. The Host keeps what was paid.
            self.abandoned.add(self.sequence)
            raise
        require(frame["id"] == self.sequence, "unexpected Host reply")
        if "error" in frame:
            raise PermissionError("Host refused or deferred request")
        return frame["result"]


class Erasure(Exception):
    pass


def read(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 32768:
        raise ValueError("invalid job")
    return json.loads(path.read_bytes())


def publish(path, result):
    tmp = path.with_suffix(".writing")
    tmp.unlink(missing_ok=True)
    with tmp.open("x", encoding="utf-8") as output:
        output.write(encode(result))
        output.flush()
        os.fsync(output.fileno())
    tmp.replace(path)


def erase(root, ledger, frame):
    params = frame["params"]
    sources = set(params["sources"])
    try:
        ledger.forget(sources)
        erased = {r[0] for r in ledger.db.execute("SELECT job FROM host_jobs WHERE erased=1")}
        operations = {"workflow:" + key for key in erased}
        runs = {r[0] for r in ledger.db.execute("SELECT run FROM dream_runs WHERE erased=1")}
        for path in root.glob("*.job"):
            job = read(path)
            plans = job.get("plans", [job])
            if (job.get("operation") in operations or job.get("action") == "unread" or job.get("run") in runs
                    or erased.intersection(job.get("jobs", []))
                    or any(plan.get("job") in erased or plan.get("episode") in erased
                           or sources.intersection(plan.get("events", [])) for plan in plans)):
                path.with_suffix(".result").unlink(missing_ok=True)
                path.with_suffix(".writing").unlink(missing_ok=True)
                path.unlink()
        send(id=frame["id"], result=dict(key=params["key"], watermark=params["watermark"],
                                         proof="workflow references removed and original jobs fenced"))
    except (OSError, sqlite3.Error, KeyError, ValueError, TypeError):
        send(id=frame["id"], error=dict(code=-32000, message="incomplete workflow erasure"))


def undo(host, job):
    """Take back a whole run of the automatic upkeep, newest change first, or one of its operations."""
    names = set(job) - {"action"}
    require(names in ({"run"}, {"operation"}), "name one run or one operation")
    return host.call("maintenance.upkeep.rollback", {name: job[name] for name in names})


def serve(root, ledger, host):
    def enqueue(day, job):
        path = root / ("scheduled-" + day + ".job")
        if path.exists():
            require(read(path) == job, "scheduled job conflict")
        else:
            require(not path.with_suffix(".result").exists(), "scheduled result conflict")
            publish(path, job)

    schedule = root / "night.schedule"
    poll_at = 0
    upkeep = None
    if AUTOMATIC in host.methods:
        from upkeep import KINDS, Upkeep, polls
        upkeep = Upkeep(host.call, polls(os.environ, ledger.config["poll_seconds"]), time.monotonic,
                        lambda kind, report: publish(root / ("upkeep-" + kind + ".last"), report))
    cleanup = os.environ.get("YUKI_PLUGIN_START_MODE") == "erasure_only"
    while True:
        try:
            if host.receive(.1) is not None:
                raise ValueError("unexpected Host reply")
        except queue.Empty:
            if cleanup:
                continue
            if ledger.config["enabled"] and time.monotonic() >= poll_at:
                poll_at = time.monotonic() + min(60, ledger.config["poll_seconds"])
                if schedule.exists():
                    try:
                        ledger.schedule(read(schedule), datetime.now(timezone.utc), enqueue)
                    except (ValueError, TypeError, KeyError, OSError) as exc:
                        print("night schedule rejected", type(exc).__name__, file=sys.stderr)
            if upkeep:
                # An operator's own night schedule asks for reviewed nights instead.
                upkeep.step(KINDS[1:] if schedule.exists() else KINDS)
            for path in sorted(root.glob("*.job")):
                result = path.with_suffix(".result")
                if result.exists() or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", path.stem):
                    continue
                try:
                    job = read(path)
                    report = undo(host, job) if job.get("action") == "undo" else ledger.execute(job)
                except (ValueError, PermissionError, TypeError, IndexError, KeyError, sqlite3.IntegrityError) as exc:
                    report = dict(state="not_completed", reason=type(exc).__name__)
                publish(result, report)
                break


def main():
    os.umask(0o077)
    root = Path(os.environ["YUKI_MEMORY_WORKFLOW_JOBS"]).resolve(strict=True)
    require(root.is_dir() and root.stat().st_uid == os.getuid() and not root.stat().st_mode & 0o077,
            "private workflow directory required")
    state = root / "workflow.sqlite"
    require(not state.is_symlink(), "invalid workflow ledger")
    fd = os.open(root / ".worker.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(sqlite3.connect(state, timeout=2)) as db:
            host = Host()
            ledger = Ledger(db, host.call, os.environ)
            while True:
                try:
                    serve(root, ledger, host)
                except Erasure as request:
                    erase(root, ledger, request.args[0])
                    if AUTOMATIC not in host.methods:
                        break
            # The Host commits ForgetResult against this live generation after
            # receiving the reply. Keep the pipe open for that commit and any
            # further obligations. A fresh generation must resume normal work.
            while True:
                try:
                    host.receive(None)
                except Erasure as request:
                    erase(root, ledger, request.args[0])


if __name__ == "__main__":
    try:
        main()
    except EOFError:
        pass
