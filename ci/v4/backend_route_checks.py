"""EXT-046 transport, credential and health checks against a disposable Rust Host."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.client import HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import tomllib
import select
import socket
import sqlite3
import ssl
from threading import Event, Thread
import time

from assembled_backend import check, digest, key


PUBLIC = {"/client/v1/meta", "/client/v1/pair", "/agents/v1/pair"}


def verify_credentials(host, surfaces, probes, revoked, connector):
    protected = {(r["method"], r["path"]) for r in surfaces if "operation_id" in r and r["path"] not in PUBLIC}
    missing = sorted(protected.difference(probes))
    check(len(protected) == 128 and not missing, f"missing protected route fixtures: {missing}")
    for method, path in sorted(protected):
        body, options = probes[method, path]
        for actor, bearer in (("revoked_device", revoked), ("connector", connector)):
            try:
                host.http(path, bearer, body, want=401, problem="unauthenticated", **options)
            except ValueError as error:
                raise ValueError(f"{actor} rejection failed for {method} {path}: {error}") from error
            host.events[-1]["actor"] = actor
    return dict(protected=len(protected), tested=["anonymous", "revoked_device", "connector"])


def aggregate_health(host, admin):
    """Pause independent SQL readers in this same store, leaving the Rust router live."""
    database = (host.data / "core.sqlite").as_uri() + "?mode=ro"
    phases = []
    for name, query in (("work", "SELECT count(*) FROM work_nodes WHERE gate(id) IS NOT NULL"),
                        ("automation", "SELECT count(*) FROM schedules WHERE gate(id) IS NOT NULL")):
        entered, resume = Event(), Event()

        def pause(value):
            entered.set()
            check(resume.wait(15), name + " history gate timed out")
            return value

        def history():
            with closing(sqlite3.connect(database, uri=True)) as db:
                db.create_function("gate", 1, pause)
                return db.execute(query).fetchone()[0]

        with ThreadPoolExecutor(max_workers=1) as pool:
            start = time.monotonic_ns()
            pending = pool.submit(history)
            try:
                check(entered.wait(4), name + " history did not reach a populated row")
                gate = time.monotonic_ns()
                health = host.http("/healthz")
                check((health["database_read"], health["database_writer"], health["status"])
                      == ("ok", "accepting", "ok"), name + " DB classification changed")
                health_end = time.monotonic_ns()
                check(health["reader_ok"] and health["writer_accepting"], name + " degraded database health")
                check(health["memory"] == {"mode": "lexical-only", "degraded": False},
                      "public lexical probe exposed details or degraded")
                check(host.http("/livez")["live"], name + " degraded process liveness")
                live_end = time.monotonic_ns()
                workers = {row["name"]: row for row in host.http("/admin/v1/health", admin)}
                database_health = workers["database"]
                check(database_health["read_available"] and database_health["writer_accepting"] and
                      database_health["healthy"], "admin database health inconsistent")
                external = workers["persistent_environment"]
                check(external["completion_receiver_running"] is None and
                      external["error_category"] == "external_health_not_reported",
                      "external runtime health claimed without evidence")
                snapshots = {owner: {field: workers[owner][field] for field in ("enabled", "running", "healthy")}
                             for owner in ("work", "automation")}
                check(all(isinstance(item["running"], bool) and item["healthy"] is None
                          for item in snapshots.values()), "worker health not classified")
                check(all(health["runtime_work"][k] == snapshots["work"][k] for k in ("enabled", "running"))
                      and health["automation_enabled"] == snapshots["automation"]["enabled"]
                      and health["automation_worker_running"] == snapshots["automation"]["running"],
                      "public worker state differs from authenticated proof")
                check(not pending.done() and not resume.is_set(), "history gate released before health")
                done = time.monotonic_ns()
            finally:
                resume.set()
            count = pending.result(timeout=4)
            check(count > 0, "empty " + name + " history")
            phases.append(dict(name=name, rows=count, workers=snapshots, error_category=external["error_category"],
                               gate_us=(gate-start)//1000, health_us=(health_end-gate)//1000,
                               live_us=(live_end-health_end)//1000, admin_us=(done-live_end)//1000))
    return dict(case="T1317", router="Rust Host", aggregate="independent SQLite reader", phases=phases,
                pending=["T1317 ASGI in-process Work/Automation history gates unavailable on Rust router"])


@contextmanager
def stream_proxy(host):
    """Forward only two GET routes, preserving the upgraded connection and SSE framing."""
    prefix = "/candidate"
    stream, connect = "/client/v1/stream", "/agents/v1/connect"
    private, cert = host.work / "proxy.key", host.work / "proxy.pem"
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, private)
    trust = ssl.create_default_context(cafile=str(cert))

    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            if self.path not in (prefix + stream, prefix + connect):
                self.send_error(404)
                return
            target = self.path[len(prefix):]
            headers = ["GET " + target + " HTTP/1.1", f"Host: 127.0.0.1:{host.port}"]
            fields = ["Authorization", "Last-Event-ID"]
            if target == connect:
                fields += ["Connection", "Upgrade", "Sec-WebSocket-Key", "Sec-WebSocket-Version"]
            else:
                headers.append("Connection: close")
            for field in fields:
                if field in self.headers:
                    headers.append(field + ": " + self.headers[field])
            try:
                with socket.create_connection(("127.0.0.1", host.port), timeout=8) as upstream:
                    upstream.sendall(("\r\n".join(headers) + "\r\n\r\n").encode("ascii"))
                    client = self.connection
                    client.settimeout(8)
                    while True:
                        ready = [client] if client.pending() else select.select([client, upstream], [], [], 10)[0]
                        if not ready:
                            return
                        for inbound in ready:
                            payload = inbound.recv(65536)
                            if not payload:
                                return
                            (upstream if inbound is client else client).sendall(payload)
            except (ConnectionError, ssl.SSLEOFError):
                # Either client may close its long-running stream between frames.
                return

    with ThreadingHTTPServer(("127.0.0.1", 0), Proxy) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        worker = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()

        def connect_tls():
            return HTTPSConnection("127.0.0.1", server.server_port, context=trust, timeout=10)

        try:
            yield connect_tls, prefix
        finally:
            server.shutdown()
            worker.join()


@contextmanager
def events(connect_tls, prefix, token, last=None):
    headers = {"Authorization": "Bearer " + token}
    if last is not None:
        headers["Last-Event-ID"] = str(last)
    with closing(connect_tls()) as wire:
        wire.request("GET", prefix + "/client/v1/stream", headers=headers)
        with closing(wire.getresponse()) as reply:
            check(reply.status == 200 and reply.headers.get_content_type() == "text/event-stream",
                  f"TLS SSE: HTTP {reply.status} or incorrect content type")
            frames = []

            def read():
                frame = {}
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    line = reply.readline()
                    check(line, "TLS SSE closed prematurely")
                    if not line.strip() and frame:
                        check(frame.get("id") == str(len(frames)+1), "TLS SSE sequence gap")
                        frames.append(frame["event"])
                        return frame["event"], json.loads(frame["data"])
                    if line.strip() and not line.startswith(b":"):
                        field, value = line.decode().split(":", 1)
                        frame[field] = value.strip()
                raise ValueError("TLS SSE incomplete frame")

            kind, snapshot = read()
            check(kind == "sync", "TLS SSE missing initial sync")
            yield snapshot, read, frames


def proxy_streams(host, token, visitor, connector, upgrade):
    if not (host.work / "proxy.pem").exists():
        return dict(pending=["TLS streaming requires openssl CLI"])
    route = "/agents/v1/connect"
    path = "/client/v1/acp/sessions"
    request = dict(request_id=key())
    with stream_proxy(host) as proxy:
        with upgrade(host, route, 401, token=token, proxy=proxy):
            pass
        with upgrade(host, route, 101, token=connector["token"], proxy=proxy) as (send, receive):
            send(dict(type="hello", protocol_version=5, device_id=connector["device_id"],
                      instances=[dict(id="tls", driver="codex", label="isolated", status="ready")]))
            send(dict(type="ping"))
            op, data = receive()
            check(op == 129 and json.loads(data)["type"] == "pong", "proxied connector did not acknowledge hello")
        with events(*proxy, token) as (initial, read, frames):
            session = host.http(path, token, request)["session_id"]
            check(session not in {row["conversation_id"] for row in initial["conversations"]},
                  "TLS test reused an existing session")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                kind, value = read()
                if kind == "conversation" and value["conversation_id"] == session:
                    break
            else:
                raise ValueError("TLS SSE did not deliver conversation")
            cursor = len(frames)
        check(host.http(path, token, request)["session_id"] == session, "TLS reconnect duplicated session")
        with events(*proxy, token, cursor) as (sync, _, _):
            check(sum(row["conversation_id"] == session for row in sync["conversations"]) == 1,
                  "TLS reconnect lost or duplicated conversation")
        with events(*proxy, visitor) as (sync, _, _):
            check(all(row["conversation_id"] != session for row in sync["conversations"]),
                  "TLS conversation leaked across accounts")
    return dict(prefix="/candidate", ws="protocol 5 hello/ping and wrong-purpose rejection",
                sse="increment, disconnect, reconnect, replay and isolation", cursor=cursor)


def same_tree_receipts(host):
    """Bind separate unit/integration evidence to source only, never to this executable."""
    root = host.binary.parent
    proof = root / "health-proof"
    tree = os.environ.get("YUKI_HOST_TREE")
    if not proof.is_dir() or not tree:
        return dict(pending=["same-tree isolation receipts missing for T1313/1314/1315/1317/4668"])
    receipts = {
        "c886e8dba8af8f8946150a959f86a499b59f2b79": (
            "bd23284414bfccf42e468147cb7d2a1b6c86f3c8",
            "fad736589a729ca6b030324b0a60d464e172decaa799c975762349fe5a8de67f"),
        "16334d3f18194f11f1f8d120868df176a7b9db76": (
            "31b8f9207c5cbaccbd6d71463ee25cc2e36050ba",
            "970231b46357efb24c21056852582967332174ff9236a871313770aa211f08cf"),
    }
    if tree not in receipts:
        return dict(pending=["isolation receipts concern another source tree"])
    commit, receipt_digest = receipts[tree]
    archive = proof / "win-docker.json"
    check(digest(archive) == receipt_digest, "container receipt changed")
    container = json.loads(archive.read_bytes())
    check((container["host"], container["engine"], container["platform"]) == ("win", "docker", "linux/amd64"),
          "wrong health isolation environment")
    suite = proof / "suite.json"
    check(digest(suite) == container["suite_sha256"], "suite digest mismatch")
    verified = json.loads(suite.read_bytes())
    check(verified["verified"] and not verified["failed"] and not verified["not_finished"],
          "incomplete isolation suite")
    required = {
        "CORE-005": ["public database classification"],
        "CORE-028": ["public hybrid probe only projects runtime availability",
                     "hybrid probe reports configured embeddings"],
        "CORE-037": ["fresh authorized reflection detail has no fabricated work",
                     "public probe exposes only reflection runtime flags", "public probe sees both running workers",
                     "character read grant does not grant health access"],
        "CORE-050": ["public reflection status excludes authorized history",
                     "cold replay and blocked requests preserve daily accounting",
                     "only the original physical reflection receipt contributes usage"],
    }
    manifests = {}
    services = set()
    implementation = ["src/main.rs", "src/host.rs", "src/store/tests.rs", "src/operator/domain/health.rs",
                      "src/host/maintenance/reflection_budget.rs", "src/memory/embedding.rs", "Cargo.lock"]
    for card, assertions in required.items():
        folder = proof / card / "ci"
        path = folder / "manifest.json"
        record = verified["cards"][card]
        check(record["exit_code"] == 0 and digest(path) == record["manifest_sha256"], card + " receipt mismatch")
        report = json.loads(path.read_bytes())
        source = report["source"]
        check(report["card"] == card and report["status"] == "verified" and report["exit_code"] == 0
              and source["commit"] == commit and not source["dirty"]
              and report["schema_version"] == host.identity["schema"], card + " wrong source or schema")
        for filename in implementation:
            check(digest(root / "host" / filename) == source["files"][filename], "health source drift: " + filename)
        answered = {a["name"] for a in report["assertions"] if a["passed"] is True}
        check(set(assertions) <= answered, card + " missing health assertion")
        services.add(report["binaries"]["service"]["sha256"])
        manifests[card] = record["manifest_sha256"]
        if card == "CORE-005":
            writer = folder / "rust-writer-tests.txt"
            check(digest(writer) == report["artifacts"][writer.name], "Rust probe tests changed")
            tests = writer.read_text().splitlines()
            for test in ("public_probes_finish_while_both_history_readers_are_blocked", "public_health_does_not_require_history_tables_or_provider_access",
                         "r01_unknown_close_stops_new_writers_while_reader_works"):
                check("test store::tests::" + test + " ... ok" in tests, "missing isolated " + test)
    check(len(services) == 1, "service differed between isolation cards")
    return dict(scope="same source tree, independent CI binaries, supplementary evidence only",
                git_tree=tree, commit=source["commit"], suite_sha256=container["suite_sha256"], manifests=manifests,
                service_sha256=services.pop(), writer_tests_sha256=digest(writer), assertions=required)


def public_status(host, mode):
    start = time.monotonic_ns()
    health = host.http("/healthz")
    read = time.monotonic_ns()
    check(host.http("/livez")["live"] is True, "liveness failed while history unavailable")
    done = time.monotonic_ns()
    check((health["status"], health["database"], health["database_read"], health["database_writer"])
          == ("ok", "ok", "ok", "accepting"), "public health reported incorrect database status")
    check(health["memory"] == dict(mode=mode, degraded=False)
          and health["memory_embedding_enabled"] is (mode == "hybrid")
          and health["memory_embedding_configured"] is (mode == "hybrid"),
          "public memory status exposed details or misreported mode")
    check(set(health["memory_self_reflection"]) == {"enabled", "running"},
          "private reflection details reached public health")
    return dict(health_us=(read-start)//1000, live_us=(done-read)//1000,
                reflection=health["memory_self_reflection"], mode=mode)


def hybrid_probe(host):
    """Hold the only embedding request at a local provider until both HTTP probes reply."""
    from backend_lifecycle import seed, wait

    entered, release, returned = Event(), Event(), Event()
    requests = []

    class Embeddings(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path != "/v1/embeddings" or body["dimensions"] != 2 or len(body["input"]) != 1:
                self.send_error(422)
                return
            requests.append(self.path)
            entered.set()
            if not release.wait(10):
                self.send_error(504)
                return
            payload = json.dumps(dict(data=[dict(index=0, embedding=[1.0, 0.0])],
                                      usage=dict(prompt_tokens=5))).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            returned.set()

    with host.running():
        seed(host, False, False)
    with ThreadingHTTPServer(("127.0.0.1", 0), Embeddings) as server:
        host.config.write_text(f"""format_version=1
listen="127.0.0.1:0"
[memory]
mode="hybrid"
[memory.embedding]
template_version=1
provider="openai_compatible"
model="isolated-health"
base_url="http://127.0.0.1:{server.server_port}/v1"
dimensions=2
""")
        worker = Thread(target=server.serve_forever, args=(.05,), daemon=True)
        worker.start()
        try:
            with host.running():
                try:
                    check(entered.wait(8), "no physical hybrid embedding request")
                    status = public_status(host, "hybrid")
                    check(not returned.is_set(), "embedding response completed before probes")
                finally:
                    release.set()
                wait(lambda: host.op("memory", "vector-status")["covered"] == 1,
                     "vector coverage missing after provider release")
                detail = host.op("memory", "vector-status")
                check(detail["total"] == 1 and detail["covered"] == 1 and not detail["degraded"],
                      "detailed vector status failed after release")
        finally:
            release.set()
            server.shutdown()
            worker.join()
    check(requests == ["/v1/embeddings"] and returned.is_set(), "health polling added embedding traffic")
    return dict(case="T1313", stage=status, transport="loopback delayed embedding", requests=len(requests),
                covered=detail["covered"])


def detail_contention(host, admin):
    """Stop the candidate's real authenticated request at SQLite writer admission."""
    uri = (host.data / "core.sqlite").as_uri()
    started, entered, resume = Event(), Event(), Event()

    def detail():
        started.set()
        return host.http("/admin/v1/health", admin)

    def dream():
        def gate(count):
            entered.set()
            check(resume.wait(12), "Dream history gate expired")
            return count

        with closing(sqlite3.connect(uri + "?mode=ro", uri=True)) as db:
            db.create_function("gate", 1, gate)
            return db.execute("SELECT gate(count(*)) FROM memory_dream_runs").fetchone()[0]

    with ThreadPoolExecutor(max_workers=2) as pool, closing(sqlite3.connect(uri + "?mode=rw", uri=True)) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            begin = time.monotonic_ns()
            waiting_detail, waiting_dream = pool.submit(detail), pool.submit(dream)
            check(started.wait(2) and entered.wait(2), "authorized health or Dream history did not start")
            time.sleep(.1)
            blocked = time.monotonic_ns()
            status = public_status(host, "lexical-only")
            check(not waiting_detail.done() and not waiting_dream.done(), "health did not overlap blocked readers")
        finally:
            db.rollback()
            resume.set()
        result = waiting_detail.result(timeout=8)
        count = waiting_dream.result(timeout=8)
        end = time.monotonic_ns()
    check(status["reflection"] == dict(enabled=True, running=True), "reflection runtime missing from public probe")
    rows = {row["name"]: row for row in result}
    check(rows["database"]["healthy"], "authorized health failed after release")
    return rows["memory_self_reflection"], dict(
        public=status, block_us=(blocked-begin)//1000, total_us=(end-begin)//1000, dream_rows=count,
        blocked=["authenticated Rust health at writer admission", "independent SQLite Dream history count"])


def reflection_probe(root, host):
    from backend_history import reflection_history
    from backend_lifecycle import declaration, job, model, seed, wait
    from backend_release import additional_operator, operator

    unauthorized = operator(host)
    admin = additional_operator(host, "YUKI_TEST_HEALTH", ["control.health.read"])
    with host.running():
        actor, entry, event, text, selector = seed(host, True, False)
    package = root / "plugins/memory-maintenance"
    spec = tomllib.loads((package / "plugin-workflow.toml").read_text())
    check(spec["id"] == "memory-workflow", "unexpected reflection package")
    jobs = host.work / "health-jobs"
    jobs.mkdir(mode=0o700)
    host.env["YUKI_MEMORY_WORKFLOW_JOBS"] = str(jobs)
    plan = dict(action="preview", kind="reflection", job="health-1", scope="own", route="review", events=[event])
    path = "/admin/v1/health"

    def running():
        return host.http("/admin/v1/plugins/{identity}", unauthorized, params={"identity": spec["id"]})["status"] == "running"

    with model(entry, text, event) as (port, calls):
        host.config.write_text(host.base + '\n[reflection_budget]\ntimezone="Asia/Shanghai"\nmax_daily_calls=2\n'
                               + declaration(spec, package, True, actor, entry, port))
        with host.running():
            wait(running, "reflection workflow did not start")
            host.http(path, unauthorized, want=403)
            initial, = [row for row in host.http(path, admin) if row["name"] == "memory_self_reflection"]
            check(initial["calls_today"] == 0 and initial["last_run_status"] is None
                  and initial["backlog"]["provider_requests"] == [], "fresh profile contains reflection history")
            archive = dict(action="archive", rows=[dict(id=1, state="paid")], watermark=selector)
            check(job(jobs, "archive", archive)["state"] == "archived", "reflection archive failed")
            first = job(jobs, "selected", plan)
            check(first["state"] == "preview" and first["count"] == 1, "reflection did not produce a real preview")
            action = dict(action="apply", job="health-1", preview=first["preview"], approved=[0])
            applied = job(jobs, "apply", action)
            check(applied["state"] == "applied" and len(applied["facts"]) == 1, "reflection never settled")
            detail, timings = detail_contention(host, admin)
            expected = [dict(attempt_kind="initial", status="succeeded", count=1, output_tokens=3)]
            check(detail["enabled"] and detail["running"] and detail["last_run_status"] == "completed"
                  and detail["calls_today"] == 1 and detail["backlog"]["provider_requests"] == expected,
                  "reflection result or provider usage differs from local model receipt")
        with host.running():
            wait(running, "reflection workflow did not restart")
            check(job(jobs, "replay", plan) == applied, "cold replay created another reflection")
            current, = [row for row in host.http(path, admin) if row["name"] == "memory_self_reflection"]
            check(current["calls_today"] == 1 and current["last_run_status"] == "completed"
                  and current["backlog"]["provider_requests"] == expected, "cold reflection accounting changed")
            host.http(path, unauthorized, want=403)
        historical = reflection_history(host, admin, unauthorized, expected)
    check(calls == ["/model"], "health probes or replay issued extra model requests")
    return dict(cases=["T1314", "T1315", "T4668"], source=digest(package / "plugin-workflow.toml"),
                model="local HTTP fixture", calls_today=current["calls_today"], providers=expected,
                last_run_status=current["last_run_status"], cold_replay=True, contention=timings, historical=historical)
