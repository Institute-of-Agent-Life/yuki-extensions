"""The upkeep of a normal install, end to end: the image's own declaration on a candidate Rust Host and a loopback
model. Messages are recorded, then nobody writes a file or approves anything. No real provider is contacted."""
import argparse
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tomllib

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ci"))
from rebuild_intake import ACTOR, Owner, sha, wait_for, write

KINDS = {"低频自我反思": "reflect", '"new_episodes"': "distill", '"memories"': "cluster",
         '"kept"': "resident", '"candidates"': "episodes", '"facts"': "profile"}
SPACE = json.dumps(["qq", "upkeep", "702"], separators=(",", ":"))


class Model:
    """Answers each kind of call from what the Host put in it."""
    def __init__(self):
        self.calls, self.lock = [], threading.Lock()
        self.broken, self.hold = set(), None
        self.accepted, self.release = threading.Event(), threading.Event()

    def seen(self, kind):
        with self.lock:
            return [data for name, data in self.calls if name == kind]

    def answer(self, kind, data):
        if kind == "reflect":
            return dict(episodes=[dict(title="one talk", importance=3, passages=[
                dict(evidence_refs=[row["ref"]], content="I heard: " + row["rendered"]) for row in data["events"]])])
        if kind == "distill":
            rows = data["messages"]
            if data["conversation"] == "group":
                return dict(memories=[dict(subject=rows[0]["speaker"], kind="preference", content=rows[0]["text"],
                                           evidence=[rows[0]["ref"]], this_group_only=True, importance=3)])
            return dict(memories=[dict(subject=row["speaker"], kind="preference", content=row["text"],
                                       evidence=[row["ref"]], importance=4) for row in rows])
        if kind == "cluster":
            refs = [row["ref"] for row in data["memories"]]
            return dict(actions=[dict(operation="merge", source_refs=refs, anchor_ref=refs[0])])
        if kind == "profile":
            return dict(entries=[], topics=[])
        return dict(selected=[])

    @contextmanager
    def serving(self):
        model = self

        class Peer(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                user = body["messages"][-1]["content"]
                system = "".join(m["content"] for m in body["messages"] if m["role"] == "system")
                kind = next(name for mark, name in KINDS.items() if mark in (system if name == "reflect" else user))
                data, _ = json.JSONDecoder().raw_decode(user)
                with model.lock:
                    model.calls.append((kind, data))
                    broken = kind in model.broken
                    model.broken.discard(kind)
                if model.hold == kind:
                    model.accepted.set()
                    model.release.wait(30)
                result = dict(memories=[dict(subject="person_1", kind="rumour")]) if broken else model.answer(kind, data)
                name = body["tools"][0]["function"]["name"]
                message = dict(role="assistant", content=None, tool_calls=[dict(id="call-1", type="function",
                    function=dict(name=name, arguments=json.dumps(result, ensure_ascii=False)))])
                raw = json.dumps(dict(choices=[dict(index=0, message=message, finish_reason="tool_calls")],
                                      usage=dict(prompt_tokens=9, completion_tokens=3, total_tokens=12))).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except ConnectionError:
                    pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Peer)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            self.release.set()
            server.shutdown()
            server.server_close()
            thread.join()


class Install(Owner):
    """The declaration of the image, with only its program and paths those of this machine."""
    def install(self, package):
        text = (ROOT / "plugins/env/python/deploy/yuki-plugins.toml").read_text()
        spec, = [row for row in tomllib.loads(text)["plugins"] if row["id"] == "memory-upkeep"]
        assert spec.pop("maintenance") == {"automatic": True}
        spec["program"] = sys.executable
        for name in ("args", "erasure_args"):
            spec[name] = [*spec[name][:-1], str(package / "python/worker.py")]
        lines = [f"{key}={json.dumps(value)}" for key, value in spec.items()]
        declared = self.root / "plugins.toml"
        declared.write_text("[[plugins]]\n" + "\n".join(lines) + "\n[plugins.maintenance]\nautomatic=true\n")
        self.probe_root.chmod(0o700)
        for name in [name for name in self.env if name.startswith(("MEMORY_", "SELF_MEMORY"))]:
            del self.env[name]
        self.env.update(YUKI_BUNDLED_PLUGINS=str(declared), YUKI_MEMORY_WORKFLOW_JOBS=str(self.probe_root),
                        MEMORY_DREAM_POLL_SECONDS="1", MEMORY_SELF_REFLECTION_POLL_SECONDS="1",
                        MEMORY_SELF_REFLECTION_QUIET_SECONDS="0", MEMORY_SELF_REFLECTION_MAX_WAIT_SECONDS="1")
        return spec["id"]

    def model(self, port):
        with (self.data / "yuki.toml").open("a", encoding="utf-8") as config:
            config.write(f'\n[main]\nendpoint="http://127.0.0.1:{port}/v1/chat/completions"\nmodel="fixture"\n'
                         'name="Yuki"\nmerge_ms=0\nroot_slots=8\nmax_input_units=4000000\nmax_output=4096\n')

    def rows(self, query, *values):
        with closing(sqlite3.connect((self.data / "core.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(query, values).fetchall()

    def ended(self, kind, count):
        """Wait until this many runs of a kind are over; the state of the last."""
        until = time.monotonic() + 30
        while True:
            runs = self.rows("SELECT id,state FROM memory_upkeep_runs WHERE kind=? AND state<>'running' ORDER BY rowid", kind)
            if len(runs) >= count:
                assert len(runs) == count, runs
                return runs[-1]
            if time.monotonic() > until:
                raise TimeoutError((kind, runs, self.rows("SELECT kind,state,reason FROM memory_upkeep_items")))
            time.sleep(.05)

    @contextmanager
    def killed(self):
        """A Host that ends without a word."""
        with (self.output / "host.log").open("ab") as log:
            process = subprocess.Popen([self.executable, "--data", self.data, "run"], cwd=self.root, env=self.env,
                                       stdout=log, stderr=log)
            try:
                yield
            finally:
                process.kill()
                process.wait()


def exercise(host, package, out, work):
    if not __debug__:
        raise RuntimeError("assertions required")
    owner, model, at = Install(work, host, out), Model(), [100]
    live = ("SELECT f.kind,v.body FROM memory_facts f JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision "
            "WHERE f.status='active' AND f.kind<>'self' ORDER BY f.number")

    def say(text, group=False):
        at[0] += 1
        frame = dict(source=f"upkeep-{at[0]}", account=user["account"], bot_stage=bot["assignment"], reply_bot="100",
                     kind="message", occurred=at[0], observed=at[0], segments=[dict(type="text", text=text)])
        if group:
            frame["space"] = SPACE
        return owner.op("ingress", "record", json.dumps(frame, ensure_ascii=False))["event"]

    def hours(dream, reflection):
        owner.env.update(MEMORY_DREAM_SCHEDULE_HOUR=str(dream), MEMORY_SELF_REFLECTION_SCHEDULE_HOURS=str(reflection))

    def settled():
        """Two polls with nothing due buy nothing."""
        count = len(model.calls)
        time.sleep(2.5)
        assert len(model.calls) == count, model.calls[count:]

    with owner.running():
        owner.op("person", "create", ACTOR)
        user = owner.op("account", "open", "qq", "upkeep", "200", 1, "--person", ACTOR, "--start", 1)
        bot = owner.op("account", "open", "qq", "upkeep", "100", 1, "--start", 1)
        owner.op("entry", "private", user["assignment"], bot["assignment"])
        owner.op("entry", "group", SPACE)
        say("I drink green tea every morning at home")
        say("I drink green tea every morning at work")
        say("I drink green tea every morning in this group", group=True)
    plugin = owner.install(package)
    with model.serving() as port:
        # No model: the plugin waits and no slot is used up.
        hours(0, 0)
        with owner.running():
            time.sleep(3)
            assert not owner.rows("SELECT 1 FROM memory_upkeep_runs") and not model.calls
        owner.model(port)
        # Dream off, reflection on.
        owner.env["MEMORY_DREAM_ENABLED"] = "false"
        with owner.running():
            assert owner.ended("reflection", 1)[1] == "completed"
            assert owner.ended("dream", 1)[1] == "failed"
            settled()
        assert not model.seen("distill")
        talks = model.seen("reflect")
        assert sorted(row["scope_type"] for row in talks) == ["group", "private"]
        for row in talks:
            text = json.dumps(row["events"])
            assert ("in this group" in text) == (row["scope_type"] == "group") and ("at home" in text) != ("in this group" in text)
        assert owner.rows("SELECT count(*) FROM memory_facts WHERE kind='self' AND visibility IN('private','group')") == [(2,)]
        assert owner.rows("SELECT count(*) FROM memory_distill_unread") == [(2,)]
        # On again within the same slot: what the switch left out is not made up for.
        del owner.env["MEMORY_DREAM_ENABLED"]
        with owner.running():
            settled()
            assert not model.seen("distill")
        # A whole night without vectors, with one reply that has to be repaired.
        model.broken.add("distill")
        hours(1, 0)
        with owner.running():
            run, state = owner.ended("dream", 2)
            assert state == "completed", owner.rows("SELECT kind,state,reason FROM memory_upkeep_items WHERE run=?", run)
            settled()
        read = model.seen("distill")
        assert len(read) == 3 and len([row for row in read if row["conversation"] == "group"]) in (1, 2)
        for row in read:
            assert ("in this group" in json.dumps(row)) == (row["conversation"] == "group")
        merged, = model.seen("cluster")
        assert merged["scope_type"] == "person" and len(merged["memories"]) == 2
        assert "in this group" not in json.dumps(merged) and all(row["evidence"] for row in merged["memories"])
        assert owner.rows("SELECT count(*) FROM memory_distill_unread") == [(0,)]
        # Each result belongs to an episode that rests on a message the result quotes.
        assert owner.rows("SELECT count(*) FROM memory_distill_results") != [(0,)]
        assert owner.rows("SELECT count(*) FROM memory_distill_results r WHERE NOT EXISTS(SELECT 1 FROM memory_evidence a"
                          " JOIN memory_evidence b ON b.event=a.event WHERE a.fact=r.fact AND b.fact=r.episode)") == [(0,)]
        now = owner.rows(live)
        assert sorted(kind for kind, _ in now) == ["person", "person_group"], now
        assert owner.rows("SELECT count(*) FROM memory_equivalences") == [(1,)]
        assert owner.rows("SELECT count(*) FROM memory_evidence e JOIN memory_equivalences q ON q.target=e.fact") == [(2,)]
        assert owner.rows("SELECT status FROM memory_dream_runs") == [("completed",)]
        assert owner.rows("SELECT count(*) FROM memory_upkeep_items WHERE input IS NOT NULL OR aliases IS NOT NULL") == [(0,)]
        # Another boot in the same slot does nothing. Then the merge is taken back, and read episodes stay read.
        operation, = owner.rows("SELECT id FROM memory_upkeep_operations WHERE kind='merge'")[0]
        with owner.running():
            settled()
            path = owner.probe_root / "back.job"
            write(path.with_suffix(".tmp"), dict(action="undo", operation=operation))
            path.with_suffix(".tmp").replace(path)
            back = wait_for(path.with_suffix(".result"), timeout=20)
            assert [row["rolled_back"] for row in back["operations"]] == [True], back
        assert sorted(kind for kind, _ in owner.rows(live)) == ["person", "person", "person_group"]
        assert owner.rows("SELECT count(*) FROM memory_distill_unread") == [(0,)]
        # The Host dies while a call is out: that call is not bought again, and the episode waits for the next night.
        with owner.running():
            say("I collect old maps", group=True)
            say("I sold my boat")
        hours(1, 2)
        with owner.running():
            owner.ended("reflection", 2)
        model.hold = "distill"
        hours(3, 2)
        before = len(model.seen("distill"))
        with owner.killed():
            assert model.accepted.wait(30)
        held, = model.seen("distill")[before:]
        model.hold = None
        model.release.set()
        with owner.running():
            run, state = owner.ended("dream", 3)
            settled()
        assert state == "partial_failed"
        assert owner.rows("SELECT reason FROM memory_upkeep_items WHERE run=? AND state='failed'", run) == [("reply_unknown",)]
        asked = model.seen("distill")[before:]
        assert len(asked) == 2 and asked.count(held) == 1
        assert owner.rows("SELECT count(*) FROM memory_distill_unread") == [(1,)]
        # What that request carried is never sent again: the next night reads only what was said since.
        with owner.running():
            say("I learned to juggle")
        hours(3, 3)
        with owner.running():
            owner.ended("reflection", 3)
        assert owner.rows("SELECT count(*) FROM memory_distill_unread") == [(2,)]
        # A person takes the message back while the model reads it: the call's result is dropped with its input.
        model.accepted.clear()
        model.release.clear()
        model.hold = "distill"
        text = "I learned to juggle"
        event, = owner.rows("SELECT id FROM events WHERE envelope LIKE ?", "%" + text + "%")[0]
        hours(4, 3)
        with owner.running():
            assert model.accepted.wait(30)
            owner.op("privacy", "erase", "erase-upkeep", ACTOR, json.dumps([event]))
            model.hold = None
            model.release.set()
            run, _ = owner.ended("dream", 4)
            until = time.monotonic() + 15
            while owner.op("privacy", "pending", plugin)["obligations"]:
                assert time.monotonic() < until, "erasure was not acknowledged"
                time.sleep(.05)
            settled()
        assert owner.rows("SELECT state,reason FROM memory_upkeep_items WHERE run=? AND kind='distill'", run) == [("failed", "source_erased")]
        assert not any(text in body for _, body in owner.rows(live))
        assert model.seen("distill").count(held) == 1
        assert owner.rows("SELECT count(*) FROM memory_distill_unread") == [(1,)]
        kept = [path for path in owner.probe_root.iterdir() if path.suffix != ".lock" and path.is_file()]
        assert not any(word.encode() in path.read_bytes() for path in kept for word in ("green tea", "old maps", "my boat", "juggle"))
        return dict(host_sha256=sha(host), model="loopback fixture", real_provider=False, calls=len(model.calls),
                    nights=4, scenes=["no_model", "disabled", "no_catch_up", "distil", "repair", "merge", "scopes",
                                      "no_vectors", "rollback", "crash", "forget"],
                    package={"python/" + name: sha(package / "python" / name)
                             for name in ("worker.py", "upkeep.py", "planning.py", "prompts.py")})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for key in ("host", "package", "out"):
        parser.add_argument("--" + key, type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        report = exercise(args.host.resolve(strict=True), args.package.resolve(strict=True), args.out.resolve(), Path(tmp))
    write(args.out / "upkeep.json", report)
