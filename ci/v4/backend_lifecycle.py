"""EXT-045. Exercise installed memory owners against the same disposable Rust Host."""
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tomllib

from assembled_backend import check, digest, key
from backend_release import lifecycle

INPUTS = ("YUKI_EXT_045_PACKAGE", "YUKI_EXT_045_RUST")


def wait(read, label):
    until = time.monotonic() + 20
    while time.monotonic() < until:
        value = read()
        if value:
            return value
        time.sleep(.12)
    raise TimeoutError(label)


def job(directory, name, body):
    path = directory / (name + ".job")
    temp = path.with_suffix(".new")
    temp.write_text(json.dumps(body))
    temp.replace(path)
    report = path.with_suffix(".result")
    wait(report.is_file, name)
    return json.loads(report.read_bytes())


@contextmanager
def model(entry, text, text_event):
    calls = []
    edit = dict(action="add", subject=dict(kind="self", visibility="private", entry=entry),
                fact_key="first-episode", body=text, metadata=dict(kind="episode"),
                evidence=[dict(kind="event", id=text_event, quote=text)])
    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            calls.append(self.path)
            if not raw or self.path != "/model":
                self.send_error(400)
                return
            answer = dict(role="assistant", content=json.dumps({"actions": [edit]}))
            data = json.dumps(dict(choices=[dict(message=answer, finish_reason="stop")],
                                   usage=dict(prompt_tokens=9, completion_tokens=3, total_tokens=12))).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port, calls
        finally:
            server.shutdown()
            thread.join()


def seed(host, workflow, thin):
    actor = key()
    host.op("person", "create", actor)
    channel = "echo" if thin else "workflow" if workflow else "quality-fixture"
    user = host.op("account", "open", "qq", channel, "200", "1", "--person", actor, "--start", "1")
    bot = host.op("account", "open", "qq", channel, "100", "1", "--start", "1")
    text = "I kept the original receipt."
    frame = dict(source=channel + "-source", account=user["account"], bot_stage=bot["assignment"],
                 reply_bot="100", kind="message", occurred=100, observed=100,
                 segments=[dict(type="text", text=text)])
    if workflow:
        entry = host.op("entry", "private", user["assignment"], bot["assignment"])["entry"]
        before = dict(frame, source=channel + "-legacy", occurred=99, observed=99)
        selector = host.op("ingress", "record", json.dumps(before), "--accept")["event"]
    else:
        frame["space"] = json.dumps(["qq", channel, "702"], separators=(",", ":"))
        entry = host.op("entry", "group", frame["space"])["entry"]
    event = host.op("ingress", "record", json.dumps(frame), "--accept")["event"]
    if not workflow:
        execution = host.op("ingress", "claim", str(event))["execution"]
        edit = dict(action="add", body=text, fact_key="quality-selected", subject=dict(kind="person", person=actor),
                    evidence=[dict(kind="event", id=event, quote=text)])
        selector = host.op("memory", "edit", execution, actor, "quality-add", json.dumps(edit))["fact"]
    return actor, entry, event, text, selector


def declaration(spec, path, workflow, actor, entry, port):
    fields = {name: spec[name] for name in ("id", "grants", "env", "args", "erasure_args")}
    fields.update(namespace=spec["id"], program=sys.executable if workflow else str(path / spec["program"]))
    if workflow:
        for name in ("args", "erasure_args"):
            check(fields[name] == ["-I", "-B", "python/worker.py"], "workflow entry changed")
            fields[name] = ["-I", "-B", str(path / "python/worker.py")]
    methods = [m for m in spec["grants"] if m.startswith("maintenance.")]
    config = "\n[[plugins]]\n" + "\n".join(f"{k}={json.dumps(v)}" for k, v in fields.items())
    config += (f'\n[plugins.maintenance.scopes.own]\nactor="{actor}"\nentry="{entry}"\n'
               f'methods={json.dumps(methods)}\n')
    if spec["id"] == "api10-echo":
        return config + 'purposes=["reflect"]\n'
    if not workflow:
        return config + 'purposes=["quality"]\nwrite_subject={kind="person",person="' + actor + '"}\n'
    return config + (
        'purposes=["reflect","dream","distill"]\nroutes=["review"]\n'
        f'write_subject={{kind="self",visibility="private",entry="{entry}"}}\n'
        '[plugins.aux_routes.review]\npurposes=["reflect","dream","distill"]\norigins=["maintenance"]\n'
        f'entries=["{entry}"]\n[plugins.aux_routes.review.profile]\n'
        f'endpoint="http://127.0.0.1:{port}/model"\nmodel="workflow-fixture"\n'
        'name="Local fixture"\nmerge_ms=0\nroot_slots=1\nmax_input_units=1000000\nmax_output=16384\n')


def exercise(host, workflow, api=None):
    source = Path(os.environ[INPUTS[0]])
    manifest = "plugin-workflow.toml" if workflow else "plugin-retained.toml"
    spec = tomllib.loads((source / manifest).read_text())
    check(spec["id"] == ("memory-workflow" if workflow else "memory-maintenance"), "wrong package identity")
    files = {manifest: source / manifest}
    if api:
        root, python, consumer, echo = api
        spec = dict(id="api10-echo", program=str(python), env=["YUKI_API10_JOBS"],
                    args=[], erasure_args=[], grants=["maintenance.history.page", "forget.owner"])
        files = {"backend_api10.py": root / "tests/peers/backend_api10.py"}
        for tree in (consumer / "src", consumer / echo):
            for item in tree.rglob("*"):
                if item.is_file():
                    files[str(item.relative_to(tree.parent))] = item
    identity = spec["id"]
    if workflow or api:
        files.update({"python/" + name: source / "python" / name
                      for name in ("worker.py", "workflow.py", "receipts.py")})
    else:
        check(spec["program"] == "yuki-memory-maintenance" and
              spec["args"] == spec["erasure_args"] == ["--retain-reports"], "retention mode required")
        files[spec["program"]] = Path(os.environ[INPUTS[1]])
    hashes = {name: digest(path) for name, path in files.items()}
    jobs = host.work / (identity + "-state")
    jobs.mkdir(mode=0o700)
    host.env[spec["env"][0]] = str(jobs)
    token = host.env["YUKI_TEST_OPERATOR"]
    endpoint = "/admin/v1/plugins/{identity}"
    history = []

    def view():
        return host.http(endpoint, token, params=dict(identity=identity))

    def action(name, body=None, want=200):
        if body is None:
            body = dict(request_id=key(), expected_revision=0 if name == "discover" else view()["revision"])
        return host.http(endpoint + "/actions/{action}", token, body, want=want,
                         params=dict(identity=identity, action=name))

    def expect(status):
        wait(lambda: view()["status"] == status, identity + " " + status)
        history.append(status)

    def enable():
        action("discover")
        expect("discovered")
        check(not view()["approved_permissions"], "implicit or revived owner grant")
        action("enable", want=409)
        decision = dict(request_id=key(), expected_revision=view()["revision"], permissions=spec["grants"])
        action("approve", decision)
        action("enable")
        expect("running")
        check(sorted(view()["approved_permissions"]) == sorted(spec["grants"]), "missing effective capability")

    def pending():
        return host.op("privacy", "pending", identity)["obligations"]

    host.config.write_text(host.base)
    with host.running():
        actor, entry, event, text, selector = seed(host, workflow or bool(api), bool(api))
    with model(entry, text, event) as (port, calls), tempfile.TemporaryDirectory(dir=host.work) as package:
        path = Path(package) / "install"
        def install():
            for name, original in files.items():
                dest = path / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(original, dest)
                check(digest(dest) == hashes[name], "owner package changed")
            if api:
                args = ["-I", "-B", str(path / "backend_api10.py")]
                spec.update(args=args, erasure_args=args)
                subprocess.run([python, *args, "--approve"], cwd=path, check=True, timeout=20,
                               env=dict(PATH=os.defpath, HOME=str(jobs), TMPDIR=str(jobs),
                                        YUKI_API10_JOBS=str(jobs)))
            elif not workflow:
                (path / spec["program"]).chmod(0o700)
            host.config.write_text(host.base + declaration(spec, path, workflow, actor, entry, port))

        with host.running():
            install()
            enable()
            if api:
                plan = dict(operation="echo-original", event=event)
                first = job(jobs, "selected", plan)
                check(first == dict(state="completed", operation=plan["operation"], count=1, unloaded=True),
                      "API 10 did not invoke and unload the installed Echo tool")
                with closing(sqlite3.connect((jobs / "api10.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
                    check(db.execute("SELECT event, body FROM effects").fetchall() == [(event, "Echo: " + text)],
                          "wrong Echo source or output")
            elif workflow:
                archive = dict(action="archive", rows=[dict(id=i, state=state) for i, state in
                               enumerate(("pending", "paid", "failed"), 1)], watermark=selector)
                check(job(jobs, "archive", archive)["state"] == "archived", "legacy watermark not saved")
                plan = dict(action="preview", kind="reflection", job="batch-1",
                            scope="own", route="review", events=[event])
                first = job(jobs, "selected", plan)
                check(first["state"] == "preview" and first["count"] == 1, "workflow preview failed")
                apply = dict(action="apply", job="batch-1", preview=first["preview"], approved=[0])
                effect = job(jobs, "apply", apply)
                check(effect["state"] == "applied" and len(effect["facts"]) == 1, "workflow apply failed")
            else:
                plan = dict(action="audit", scope="own", purpose="quality", fact=selector)
                first = job(jobs, "selected", plan)
                check(first["state"] == "completed" and first["erasure_refs"] and
                      first["result"]["audit"]["paid_calls"] == 0, "missing retained hygiene report")
            receipt = digest(jobs / "selected.result")
        with host.running():
            expect("running")
            check(job(jobs, "replay", plan) == (effect if workflow else first), "original review changed at restart")
            if workflow:
                check(job(jobs, "apply-again", apply) == effect, "repeated workflow effect")
            action("disable")
            expect("disabled")
            erase_key = "forget-" + identity
            erased = host.op("privacy", "erase", erase_key, actor, json.dumps([event]))
            obligation, = pending()
            check(obligation["key"] == erase_key and obligation["watermark"] == erased["watermark"]
                  and obligation["sources"] == [event], "wrong pending owner obligation")
            if not workflow and not api:
                check(obligation["callback_sources"] == [] and
                      sorted(obligation["erasure_refs"]) == sorted(first["erasure_refs"]),
                      "retained references differ or expose native identifiers")
            problems = action("doctor")["effective_state"]["diagnostics"]["problems"]
            check("erasure_pending" in problems, "disabled owner lost pending diagnosis")
            host.config.write_text(host.base)
            action("discover")
            expect("unavailable")
            shutil.rmtree(path)  # Only this test's disposable installation, never the state volume.
            check(pending() == [obligation] and digest(jobs / "selected.result") == receipt,
                  "uninstall incorrectly cleared private state or obligation")
        with host.running():
            expect("unavailable")
            check(pending() == [obligation], "owner obligation lost across cold start")
            install()
            enable()
            wait(lambda: not pending(), "owner did not acknowledge cleanup")
            for name in ("selected", "replay", "apply", "apply-again"):
                check(not (jobs / (name + ".result")).exists(), "private report survived acknowledgment")
            if api:
                with closing(sqlite3.connect((jobs / "api10.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
                    check(db.execute("SELECT erased,event,body,receipt FROM effects").fetchall()
                          == [(1, None, None, None)], "Echo still has private data")
                    check(db.execute("SELECT value FROM kv WHERE space='stats' AND key='tool_calls'").fetchone()
                          == ("1",), "cold restart repeated the original Echo call")
                action("disable")
                expect("disabled")
                action("enable")
                expect("running")
                check(job(jobs, "fenced", plan) == dict(state="not_completed"), "forgotten Echo replayed")
            elif workflow:
                with closing(sqlite3.connect((jobs / "workflow.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
                    check(db.execute("SELECT erased,events,proof,request,preview,receipt FROM host_jobs "
                                     "WHERE job='batch-1'").fetchone() == (1, "[]", "", None, None, None),
                          "workflow ledger retained the erased payload")
            check("erasure_pending" not in action("doctor")["effective_state"]["diagnostics"]["problems"],
                  "acknowledged cleanup still pending")
            action("disable")
            expect("disabled")
        check(calls == (["/model"] if workflow else []), "unexpected model call or duplicate purchase")
    return dict(owner=identity, package=hashes, transitions=history, watermark=erased["watermark"],
                pending_before=1, pending_after=0, original_result_sha256=receipt, loopback_calls=len(calls))


def owners(root, host):
    result = lifecycle(root, host)
    result["owners"] = [exercise(host, workflow) for workflow in (True, False)]
    import language_runner as lr
    from api10_bundle import ECHO, UNIT, materialize
    place = lr.formal_place("backend-api10", root=root, scope=(UNIT,))
    try:
        place.require(("python", "uv"))
        bundle, requirements, consumer = materialize(root / UNIT, place.work, "EXT-045")
        directory = place.work / "runtime"
        python = lr.env_python(directory)
        place.run(["uv", "venv", "--python", lr.interpreter(place.lock, place), directory], place.work)
        place.run(["uv", "pip", "install", "--python", python, "--only-binary", ":all:",
                   "--require-hashes", "-r", requirements], place.work)
        result["owners"].append(exercise(host, False, (root, python, consumer, ECHO)))
        result["api10"] = dict(bundle, plugin=ECHO, adapter="isolated stdio owner")
    finally:
        place.reclaim()
    check(not place.escapes() and not place.residue(), "API 10 lifecycle escaped controlled workspace")
    result["pending"] = []
    return result
