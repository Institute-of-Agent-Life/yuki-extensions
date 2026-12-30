"""Run the locked Desktop ApiClient against an isolated Rust Host over one TLS subpath."""
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import tarfile
import tempfile
from threading import Thread

from assembled_backend import check, digest, key

DESKTOP = "4157b0bb6064b39faffda2aa4323ae7b02a28c27"
CLIENT = "4778e490e96f156de0030eef8868c8bc68fbf36569930fea069d80c7bfe0f62b"
NODE = "9aa8e9d2298ab68c600bd6fb86a6c13bce11a4eca1ba9b39d79fa021755d7c37"
PREFIX = "/candidate"
AGENT = "desktop/1.0.0-beta.12 (linux/x64)"

# No replacement fetcher. The old implementation builds URLs, serializes mutations,
# checks envelopes and maps ambiguous transport failures and public problem codes.
RUN = """
import { ApiClient, ApiError } from './client.mts'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
const args = JSON.parse(readFileSync(0, 'utf8'))
const client = (token, ns = 'client/v1') =>
  new ApiClient(args.url, token, undefined, '1.0.0-beta.12', fetch, ns)
const device = client(args.device)
const visitor = client(args.visitor)
const operator = client(args.admin, 'admin/v1')
const problem = (promise, code) => assert.rejects(promise, e => e instanceof ApiError && e.code === code)
await problem(client(args.connector).get('me'), 'unauthenticated')
await problem(client(args.admin).get('me'), 'unauthenticated')
await problem(client(args.visitor, 'admin/v1').get('works'), 'forbidden')
await problem(visitor.get('computer'), 'forbidden')
assert.equal((await device.get('me')).person_id, args.person)
const works = await operator.get('works')
assert.ok(Array.isArray(works.items))
const computer = await device.get('computer')
assert.equal(computer.environment, 'unavailable')
const fact = 'memory/facts/' + args.fact
const before = await device.get(fact)
assert.equal(before.text, 'Favorite tea is oolong.')
const mutation = {request_id: args.request, expected_revision: before.revision,
                  action: 'correct', text: 'Favorite tea is black.'}
const change = fact + '/corrections'
await problem(visitor.post(change, mutation), 'not_found')
await problem(device.post(change, mutation), 'transport_unknown')
const lookup = 'requests/' + args.request
const receipt = await device.get(lookup)
assert.equal(receipt.found, true)
assert.equal(receipt.operation_kind, 'client.memory_correction')
assert.equal(receipt.result.replay, false)
assert.equal(receipt.result.event_id, receipt.event_id)
const replay = await device.post(change, mutation)
assert.deepEqual(replay, {...receipt.result, replay:true})
await problem(device.post(change, {...mutation, text:'conflicting'}), 'request_conflict')
assert.deepEqual(await device.get(lookup), receipt)
const after = await device.get(fact)
assert.equal(after.text, mutation.text)
assert.equal(after.revision, receipt.result.revision)
assert.notEqual(before.revision, after.revision)
process.stdout.write(JSON.stringify({event:receipt.event_id, version:process.version,
                                    works:works.items.length, environment:computer.environment}))
"""


def install(folder, archive, client):
    check(not archive.is_symlink() and digest(archive) == NODE, "unreviewed Node runtime")
    check(not client.is_symlink() and digest(client) == CLIENT, "different Desktop API client")
    # The .mts extension tells Node to use ES modules without changing a byte of the source.
    shutil.copyfile(client, folder / "client.mts")
    check(digest(folder / "client.mts") == CLIENT, "installed client differs")
    node = folder / "node"
    with tarfile.open(archive, "r:xz") as bundle:
        member = bundle.getmember("node-v22.22.0-linux-x64/bin/node")
        check(member.isfile() and member.size < 160_000_000, "unexpected Node executable")
        with bundle.extractfile(member) as source, node.open("xb") as target:
            shutil.copyfileobj(source, target)
    node.chmod(0o700)
    return node


def exercise(root, host, token, visitor_token, admin, person, connector_token):
    client = root.parent / "legacy-client.ts"
    archive = root.parent / "legacy-node.tar.xz"
    cert, private = host.work / "proxy.pem", host.work / "proxy.key"
    missing = [p.name for p in (client, archive, cert, private) if not p.is_file()]
    if missing:
        return dict(pending=["legacy TLS client missing " + ", ".join(missing)])
    census = json.loads((root / "ci/v4/main-api-operations.json").read_bytes())
    check(census["reference"] == DESKTOP, "client not from the reviewed Desktop revision")
    facts = "/client/v1/memory/facts"
    fact, = [row for row in host.http(facts, token, query=dict(about="me"))["items"]
             if row["text"] == "Favorite tea is oolong."]
    operation = key()
    detail = facts + "/" + str(fact["fact_id"])
    correction = detail + "/corrections"
    lookup = "/client/v1/requests/" + operation
    reads = {"/client/v1/me", "/client/v1/computer", "/admin/v1/works", detail, lookup}
    observed, original = [], []

    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            if self.path not in {PREFIX + path for path in reads}:
                self.send_error(404)
                return
            self.forward(None)

        def do_POST(self):
            if self.path != PREFIX + correction:
                self.send_error(404)
                return
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 4096:
                self.send_error(413)
                return
            self.forward(self.rfile.read(size))

        def forward(self, payload):
            if self.headers.get("X-Yuki-Client") != AGENT:
                self.send_error(400)
                return
            headers = {"Authorization": self.headers["Authorization"], "X-Yuki-Client": AGENT}
            if payload is not None:
                headers["Content-Type"] = "application/json"
            route = self.path[len(PREFIX):]
            with closing(HTTPConnection("127.0.0.1", host.port, timeout=6)) as upstream:
                upstream.request(self.command, route, payload, headers)
                reply = upstream.getresponse()
                raw = reply.read()
                observed.append(dict(path=self.path, method=self.command, status=reply.status))
                if route == correction and reply.status == 200 and not original:
                    original.append(json.loads(raw)["data"])
                    # Drop the first acknowledgement only after the Host committed the mutation.
                    self.close_connection = True
                    return
                self.send_response(reply.status)
                self.send_header("Content-Type", reply.getheader("Content-Type"))
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, private)
    with tempfile.TemporaryDirectory(dir=host.work) as scratch, ThreadingHTTPServer(("127.0.0.1", 0), Proxy) as proxy:
        folder = Path(scratch)
        node = install(folder, archive, client)
        proxy.socket = context.wrap_socket(proxy.socket, server_side=True)
        thread = Thread(target=proxy.serve_forever, args=(.05,), daemon=True)
        thread.start()
        try:
            data = dict(url=f"https://127.0.0.1:{proxy.server_port}{PREFIX}", person=person, device=token,
                        visitor=visitor_token, connector=connector_token, admin=admin, request=operation,
                        fact=fact["fact_id"])
            # Credentials cross an anonymous stdin pipe only. No debug logs, arguments or saved profiles.
            result = subprocess.run([node, "--experimental-transform-types", "--input-type=module", "-e", RUN],
                                    cwd=folder, env=dict(PATH=os.defpath, HOME=scratch, TMPDIR=scratch,
                                                         NODE_EXTRA_CA_CERTS=str(cert)),
                                    input=json.dumps(data).encode(), capture_output=True, timeout=40)
            check(result.returncode == 0, "legacy Desktop API client failed after TLS requests: " + json.dumps(observed))
            summary = json.loads(result.stdout)
        finally:
            proxy.shutdown()
            thread.join()
    check(summary["version"] == "v22.22.0", "wrong legacy client runtime")
    check([row["status"] for row in observed if row["method"] == "POST"] == [404, 200, 200, 409],
          "wrong correction or retry sequence")
    receipt = host.http("/client/v1/requests/{request_id}", token, params=dict(request_id=operation))
    check(original == [receipt["result"]] and summary["event"] == receipt["event_id"],
          "client and Host disagree about original effect")
    return dict(source=DESKTOP, client_sha256=CLIENT, node_archive_sha256=NODE,
                runtime="original TypeScript ApiClient under Node, no Electron UI", requests=observed,
                fault="first correction acknowledgement dropped", request_id=operation, **summary)
