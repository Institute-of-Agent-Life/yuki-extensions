"""Consume the installed reader over stdio. Only the Host peer and HTTP page are fixtures."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import queue
import subprocess
import threading
import tomllib


def verify(package):
    legacy = consume(package, "read_webpage", "webpage_read")
    internal = consume(package, "webpage_read", "read_webpage")
    assert legacy["page"] == internal["page"]
    return {"legacy": legacy, "internal": internal}


def consume(package, expected, denied):
    manifest = package / ("plugin-" + expected.replace("_", "-") + ".toml")
    config = tomllib.loads(manifest.read_text())
    (tool,) = config["tools"]
    schema = tool["schema"]
    assert tool["name"] == expected and schema["required"] == ["url"]
    assert schema["additionalProperties"] is False and set(schema["properties"]) == {"url", "question"}
    assert config["program"] == "yuki-web-fetch" and config["grants"] == ["tool.call"]
    revision = hashlib.sha256(manifest.read_bytes()).hexdigest()
    binding = dict(namespace="web-fetch", grants=config["grants"], manifest_revision=revision,
                   declarations=[dict(kind="tool", name=tool["name"], revision=1)])
    requests = []
    target = "93.184.216.34:8100"
    url = f"http://{target}/page"

    class LocalPage(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def do_CONNECT(self):
            if self.path != target:
                self.send_error(403)
                return
            self.send_response(200, "Connection established")
            self.end_headers()
            self.close_connection = False

        def do_GET(self):
            requests.append([self.headers["Host"], self.path])
            content = b"<html><style>hidden</style><p>Public &amp; original</p></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    with ThreadingHTTPServer(("127.0.0.1", 0), LocalPage) as server:
        env = dict(PATH=os.environ["PATH"], YUKI_PLUGIN_BINDING=json.dumps(binding),
                   YUKI_WEB_FETCH_HTTP_PROXY=f"http://127.0.0.1:{server.server_port}",
                   YUKI_WEB_FETCH_NO_PROXY="")
        with subprocess.Popen([package / config["program"]], cwd=package, env=env, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE) as proc:
            frames = queue.Queue()

            def pump():
                for line in proc.stdout:
                    frames.put(line)
                frames.put(None)

            def read():
                line = frames.get(timeout=15)
                if not line:
                    raise RuntimeError("installed web-fetch exited during handshake or call")
                return json.loads(line)

            def write(**fields):
                proc.stdin.write(json.dumps(dict(jsonrpc="2.0", **fields)).encode() + b"\n")
                proc.stdin.flush()

            def call(number, args, checks, revoke=False):
                handle = f"release-{number}"
                write(method="tool.call", id=number,
                      params=dict(name=tool["name"], operation=handle, handle=handle, revision=revision,
                                  parent=None, ordinal=None, arguments=args))
                for i in range(checks):
                    status = read()
                    assert status["method"] == "tool.status" and status["params"] == {"handle": handle}
                    state = "revoked" if revoke and i + 1 == checks else "dispatched"
                    write(id=status["id"], result=dict(handle=handle, state=state))
                frame = read()
                assert frame["id"] == number and "error" not in frame
                return frame["result"]

            threading.Thread(target=server.serve_forever, daemon=True).start()
            threading.Thread(target=pump, daemon=True).start()
            try:
                init = read()
                assert init["method"] == "initialize" and init["params"]["declarations"] == binding["declarations"]
                methods = [dict(name=name, revision=1) for name in ("initialize", "tool.call", "tool.status")]
                write(id=init["id"], result=dict(version={"major": 1, "minor": 0}, schema_revision=1,
                      features=["initialize"], extension_points=[], host_schema_revision=2, method_revisions=methods,
                      namespace=binding["namespace"], grants=config["grants"], manifest_revision=revision))
                write(method="tool.call", id=100,
                      params=dict(name=denied, operation="foreign", handle="foreign", revision=revision,
                                  parent=None, ordinal=None, arguments={"url": url}))
                refused = read()
                assert refused["id"] == 100 and refused["error"]["code"] == -32601
                for i, (args, error) in enumerate([
                    ({}, "invalid_url"), ({"url": url, "extra": True}, "invalid_arguments"),
                    ({"url": url, "question": None}, "invalid_question"),
                    ({"url": "http://127.0.0.1/"}, "private_url")
                ], 101):
                    assert call(i, args, 0) == {"ok": False, "error": error}
                assert call(105, {"url": url}, 1, True)["error"] == "scope_unavailable"
                assert not requests
                assert call(106, {"url": url}, 2, True)["error"] == "scope_unavailable"
                answer = call(107, {"url": url}, 2)
                assert answer["ok"] is True
                source, = answer["data"]["sources"]
                assert source["url"] == url and source["relevant_content"] == "Public & original"
                assert call(108, {"url": url}, 2) == answer
                assert requests == [[target, "/page"]] * 2
                assert call(109, {"url": url, "question": "哪一页"}, 2)["data"]["query"] == "哪一页"
                assert requests == [[target, "/page"]] * 3
                proc.stdin.close()
                assert proc.wait(timeout=5) == 0
            finally:
                if proc.poll() is None:
                    proc.kill()
                server.shutdown()
    return dict(transport="real stdio worker + loopback HTTP fixture", tool=tool["name"],
                page=source, requests=requests, rejected=7, manifest_sha256=revision)
