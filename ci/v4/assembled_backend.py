"""Run only an explicitly pinned Rust candidate, in a fresh directory in the inherited slot."""
from contextlib import contextmanager
from hashlib import file_digest
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import platform
import re
import select
import subprocess
import tempfile
import time
from urllib.parse import urlencode
from uuid import uuid4

from case_kit import held_slot

SOURCE = "704dd0bb48d25cd2997aa7cb1deb61aa456221d8"
HOST = ("YUKI_HOST_BINARY", "YUKI_HOST_SHA256", "YUKI_HOST_COMMIT")


def check(ok, label):
    if not ok:
        raise ValueError(label)


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def receipt(folder, card, required, *, phase="acceptance"):
    data = json.loads((folder / "manifest.json").read_bytes())
    check((data["task"], data["host"], data["phase"], data["status"]) == (card, "win", phase, "PASS"),
          card + " requires successful win " + phase)
    for name in required:
        check(digest(folder / name) == data["files"][name], card + " evidence changed: " + name)
    return data


def contract(root, folder):
    index = root / "ci/v4/main-api-operations.json"
    check(digest(index) == "5fc8a1c39f41a9377e9f574d77d50a0e86fc4168aee03f24e0637f07ba4bb166",
          "operation census changed")
    audit = json.loads(index.read_bytes())
    files = ["client-api.openapi.json", "admin-api.openapi.json", "contract-bundle.json",
             "client-rev21-route-inventory.json"]
    receipt(folder, "EXT-078", files)
    bundle = json.loads((folder / files[2]).read_bytes())
    check((bundle["commit"], bundle["desktop"]) == (SOURCE, audit["reference"]), "contract source mismatch")
    exported = json.loads((folder / files[3]).read_bytes())
    operations = audit["operations"]
    expected = [{key: row[key] for key in ("api", "path", "method", "operation_id")} for row in operations]
    check(len(expected) == 131 and sorted(expected, key=lambda r: (r["api"], r["path"], r["method"])) == exported,
          "wrong route inventory")
    for api, count in (("client", 76), ("admin", 55)):
        path = folder / (api + "-api.openapi.json")
        expected = audit["artifacts"][api]
        actual = bundle["files"][api]
        # EXT-078 can produce the reviewed enum order directly. Only the original export
        # and the exact reviewed Desktop bytes are allowed; never accept an arbitrary permutation.
        exported = digest(path)
        check(exported == actual["export_sha256"] and actual["desktop_sha256"] == expected["desktop_sha256"]
              and (exported == expected["export_sha256"] or
                   (exported == expected["desktop_sha256"] and actual["enum_order"] == [])),
              api + " contract bytes changed")
        paths = json.loads(path.read_bytes())["paths"]
        rows = [row for row in operations if row["api"] == api]
        check(len(rows) == count, api + " count")
        for row in rows:
            spec = paths[row["path"]][row["method"].lower()]
            check(row["operation_id"] == spec["operationId"] and sorted(spec["responses"]) == sorted(row["responses"]),
                  "operation differs: " + row["operation_id"])
    return {"bundle_sha256": digest(folder / files[2]), "baseline": SOURCE,
            "surfaces": operations + audit["additional_surfaces"]}


def key():
    return str(uuid4())


class Candidate:
    def __init__(self, work):
        self.binary = Path(os.environ[HOST[0]])
        self.digest = os.environ[HOST[1]]
        self.commit = os.environ[HOST[2]]
        check(self.binary.is_absolute() and not self.binary.is_symlink() and self.binary.is_file(), "host file required")
        check(re.fullmatch("[0-9a-f]{40}", self.commit) and int(self.commit, 16), "host commit required")
        check(digest(self.binary) == self.digest, "host digest mismatch")
        with self.binary.open("rb") as stream:
            elf = stream.read(20)
        check(elf[:6] == b"\x7fELF\x02\x01" and elf[18:] == b"\x3e\x00", "Linux amd64 binary required")
        self.work = work
        self.data = work / "data"
        self.env = dict(PATH=os.defpath, HOME=str(work), TMPDIR=str(work), LANG="C.UTF-8")
        self.events = []
        self.port = None
        init = self.command("init", "--memory-mode", "lexical-only")
        check(init["status"] == "initialized", "Host init failed")
        self.identity = {"commit": self.commit, "binary_sha256": self.digest, "schema": init["schema_version"]}
        self.config = self.data / "yuki.toml"
        self.base = self.config.read_text()
        check('listen = "127.0.0.1:0"' in self.base, "Host must bind loopback")

    def argv(self, *args):
        check(digest(self.binary) == self.digest, "Host changed during check")
        return [self.binary, "--data", self.data, *args]

    def command(self, *args):
        child = subprocess.run(self.argv(*args), cwd=self.work, env=self.env, capture_output=True,
                               stdin=subprocess.DEVNULL, timeout=20)
        check(child.returncode == 0, "Host command failed: " + " ".join(args[:2]))
        return json.loads(child.stdout)

    def op(self, *args):
        return self.command("operator", *args)

    @contextmanager
    def running(self, *, interrupt=False):
        with subprocess.Popen(self.argv("run"), cwd=self.work, env=self.env, stdout=subprocess.PIPE,
                              stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as server:
            try:
                check(select.select([server.stdout], [], [], 25)[0], "Host start timeout")
                boot = json.loads(server.stdout.readline())
                check(boot["status"] == "ready" and boot["listen"].startswith("127.0.0.1:"), "not loopback")
                self.port = int(boot["listen"].split(":")[1])
                check(self.http("/livez")["live"] is True, "not live")
                check(self.http("/readyz")["ready"] is True, "not ready")
                health = self.http("/healthz")
                check(health["reader_ok"] and health["writer_accepting"], "store not ready")
                meta = self.http("/client/v1/meta")
                check((meta["api_revision"], meta["connector_protocol"]) == (21, 5), "Host revision mismatch")
                check(meta.get("server_revision") == self.commit, "Host revision does not match compiled source")
                yield meta
                if interrupt:
                    # Only terminate the disposable candidate we spawned in this case.
                    server.kill()
                    check(server.wait(timeout=10) == -9, "Host did not stop at the interruption point")
                else:
                    self.op("shutdown")
                    check(server.wait(timeout=15) == 0, "Host shutdown failed")
            finally:
                self.port = None
                if server.poll() is None:
                    server.kill()
                    server.wait(timeout=10)

    def http(self, route, token=None, body=None, *, want=200, params=None, method=None,
             conversation=None, problem=None, query=None, binary=False):
        method = method or ("POST" if body is not None else "GET")
        headers = {"Content-Type": "application/json"}
        if conversation:
            headers["X-Yuki-Conversation"] = conversation
        if token:
            headers["Authorization"] = "Bearer " + token
        connection = HTTPConnection("127.0.0.1", self.port, timeout=10)
        start = time.monotonic_ns()
        try:
            path = route.format(**(params or {}))
            if query:
                path += "?" + urlencode(query)
            if isinstance(body, bytes):
                headers["Content-Type"] = "application/octet-stream"
                data = body
            else:
                data = None if body is None else json.dumps(body)
            connection.request(method, path, data, headers)
            reply = connection.getresponse()
            payload = reply.read()
            actor = next((name.removeprefix("YUKI_TEST_").lower() for name, value in self.env.items()
                          if name.startswith("YUKI_TEST_") and token == value), "device" if token else "anonymous")
            self.events.append(dict(method=method, path=route, status=reply.status, actor=actor,
                                    elapsed_us=(time.monotonic_ns() - start) // 1000))
            check(reply.status == want, f"{method} {route}: HTTP {reply.status} expected {want}")
            if want >= 400:
                if problem:
                    check(json.loads(payload)["problem"]["code"] == problem, route + " wrong problem code")
                    self.events[-1]["problem"] = problem
                return None
            if binary:
                return payload, reply.getheader("ETag")
            decoded = json.loads(payload)
            return decoded.get("data", decoded) if isinstance(decoded, dict) else decoded
        finally:
            connection.close()

    def route_support(self, path):
        """Observe the router's Allow header independently from actual operation results."""
        connection = HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            connection.request("OPTIONS", path)
            reply = connection.getresponse()
            reply.read()
            check(reply.status in (200, 204, 404, 405), "unexpected route metadata response")
            return dict(status=reply.status, allow=sorted({
                method.strip() for method in reply.getheader("Allow", "").split(",") if method.strip()}))
        finally:
            connection.close()

    @contextmanager
    def stream(self, token, *, last=None):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=10)
        route = "/client/v1/stream"
        start = time.monotonic_ns()
        headers = {"Authorization": "Bearer " + token}
        if last is not None:
            headers["Last-Event-ID"] = str(last)
        try:
            connection.request("GET", route, headers=headers)
            response = connection.getresponse()
            check(response.status == 200 and response.headers.get_content_type() == "text/event-stream",
                  "missing SSE response")
            frames = []

            def read():
                deadline = time.monotonic() + 10
                frame = {}
                while time.monotonic() < deadline:
                    line = response.readline()
                    if not line:
                        check(not frame, "truncated SSE frame")
                        return None
                    if not line.strip() and frame:
                        check(frame["id"] == str(len(frames) + 1), "SSE sequence gap")
                        frames.append(frame["event"])
                        return frame["event"], json.loads(frame["data"])
                    if line.strip() and not line.startswith(b":"):
                        field, value = line.decode().split(":", 1)
                        frame[field] = value.strip()
                raise ValueError("no complete SSE frame")

            initial = read()
            check(initial and initial[0] == "sync", "wrong SSE initial event")
            self.events.append(dict(method="GET", path=route, status=response.status, frame="sync", actor="device",
                                    frames=frames, last_event_id=last, elapsed_us=(time.monotonic_ns() - start) // 1000))
            yield initial[1], read, frames
        finally:
            connection.close()

    def sync(self, token, *, last=None):
        with self.stream(token, last=last) as (snapshot, _, _):
            return snapshot

    def pair(self, person, purpose="chat"):
        issued = self.op("personal", "issue", person, key(), purpose)
        path = "/client/v1/pair" if purpose == "chat" else "/agents/v1/pair"
        return self.http(path, body={"code": issued["code"], "device_label": "isolated test"})


def history_contention(host, reader, query):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    import sqlite3
    from threading import Barrier

    barrier = Barrier(3, timeout=4)

    def fetch(path, args=None):
        barrier.wait()
        return host.http(path, reader, query=args)

    db = host.data / "core.sqlite"
    with ThreadPoolExecutor(max_workers=2) as pool, closing(sqlite3.connect(db.as_uri() + "?mode=rw", uri=True)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        try:
            works = pool.submit(fetch, "/admin/v1/works")
            usage = pool.submit(fetch, "/admin/v1/models/stats", query)
            barrier.wait()
            time.sleep(0.1)
            start = time.monotonic_ns()
            check(host.http("/livez")["live"], "Host stalled under history pressure")
            health = host.http("/healthz")
            elapsed = (time.monotonic_ns() - start) // 1000
            check(health["reader_ok"] and health["writer_accepting"], "history contention degraded health")
            check(not works.done() and not usage.done(), "history requests did not overlap health checks")
        finally:
            lock.rollback()
        check("items" in works.result(timeout=8) and "summary" in usage.result(timeout=8),
              "history reads failed after releasing writer")
    return dict(health_us=elapsed, overlapping=["work.list", "model.stats"], contention="SQLite BEGIN IMMEDIATE")


def tls_proxy(host, device, visitor, admin, person, connector):
    from contextlib import closing
    from http.client import HTTPSConnection
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import ssl
    from threading import Thread

    import shutil
    if not shutil.which("openssl"):
        return dict(pending=["TLS proxy requires openssl CLI"])
    private, cert = host.work / "proxy.key", host.work / "proxy.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-keyout", private, "-out", cert], check=True, capture_output=True, timeout=10)
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert, private)
    trust = ssl.create_default_context(cafile=str(cert))
    prefix = "/candidate"
    me, works, computer = "/client/v1/me", "/admin/v1/works", "/client/v1/computer"

    facts = "/client/v1/memory/facts"
    listing = host.http(facts, device, query=dict(about="me"))["items"]
    fact, = [item for item in listing if item.get("text") == "Favorite tea is green."]
    detail = facts + "/" + str(fact["fact_id"])
    correction = detail + "/corrections"

    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            if self.path != prefix + correction:
                self.send_error(404)
                return
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 4096:
                self.send_error(413)
                return
            self.forward(self.rfile.read(size))

        def do_GET(self):
            if self.path not in {prefix + route for route in (me, works, computer, detail)}:
                self.send_error(404)
                return
            self.forward()

        def forward(self, data=None):
            headers = {"Authorization": self.headers["Authorization"]} if "Authorization" in self.headers else {}
            if data is not None:
                headers["Content-Type"] = "application/json"
            with closing(HTTPConnection("127.0.0.1", host.port, timeout=6)) as upstream:
                upstream.request(self.command, self.path[len(prefix):], body=data, headers=headers)
                reply = upstream.getresponse()
                body = reply.read()
                self.send_response(reply.status)
                self.send_header("Content-Type", reply.getheader("Content-Type"))
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

    observed = []
    with ThreadingHTTPServer(("127.0.0.1", 0), Proxy) as proxy:
        proxy.socket = server_context.wrap_socket(proxy.socket, server_side=True)
        worker = Thread(target=proxy.serve_forever, args=(0.05,), daemon=True)
        worker.start()

        def request(path, token, status, body=None):
            method = "GET" if body is None else "POST"
            headers = {"Authorization": "Bearer " + token} if token else {}
            data = None
            if body is not None:
                headers["Content-Type"] = "application/json"
                data = json.dumps(body)
            with closing(HTTPSConnection("127.0.0.1", proxy.server_port, context=trust, timeout=8)) as connection:
                connection.request(method, path, body=data, headers=headers)
                reply = connection.getresponse()
                check(reply.status == status, f"TLS {path}: HTTP {reply.status} expected {status}")
                observed.append(dict(method=method, path=path, status=reply.status))
                payload = reply.read()
                if status == 200:
                    result = json.loads(payload)
                    return result.get("data", result)

        try:
            request(me, None, 404)
            request(prefix + me, None, 401)
            request(prefix + me, connector, 401)
            check(request(prefix + me, device, 200)["person_id"] == person, "TLS principal changed")
            request(prefix + works, visitor, 403)
            check("items" in request(prefix + works, admin, 200), "TLS history missing")
            request(prefix + computer, visitor, 403)
            check("environment" in request(prefix + computer, device, 200), "TLS computer unavailable")
            original = request(prefix + detail, device, 200)
            change = dict(request_id=key(), expected_revision=original["revision"],
                          action="correct", text="Favorite tea is oolong.")
            request(prefix + correction, visitor, 404, dict(change, request_id=key()))
            check(not request(prefix + correction, device, 200, change)["replay"], "first TLS correction replayed")
            check(request(prefix + correction, device, 200, change)["replay"], "TLS correction repeated")
            current = request(prefix + detail, device, 200)
            check(current["text"] == change["text"] and current["revision"] != original["revision"],
                  "TLS correction did not persist")
        finally:
            proxy.shutdown()
            worker.join()
    return dict(transport="loopback TLS reverse proxy, ephemeral certificate", requests=observed)


def stage(root, card, report_name, execute, *, needs=(), preparation=False):
    slot = held_slot(root, card)
    check(platform.system() == "Linux" and platform.machine() == "x86_64" and os.environ.get("YUKI_V4_HOST") == "win",
          "requires win Linux amd64 Docker")
    missing = [name for name in (*HOST, *needs) if not os.environ.get(name)]
    if missing:
        return report_name, dict(slot=slot, status="BLOCKED", missing=missing)
    with tempfile.TemporaryDirectory(prefix="candidate-") as folder:
        host = Candidate(Path(folder))
        result = execute(host)
        result.update(slot=slot, host=host.identity, http=host.events)
        check(digest(host.binary) == host.digest, "Host digest changed")
    if result.get("pending"):
        result["card_status"] = "PARTIAL"
        if not preparation:
            result["status"] = "BLOCKED"
    return report_name, result
