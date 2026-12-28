import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import threading
from uuid import uuid4

import httpx
import pytest

from yuki.client_api.openapi import SHA256
from yuki.client_sdk import ClientProblem, Outbox, PersonalClient
from yuki.client_sdk.cli import add_client_parser, client_command


def parse(*args):
    parser = argparse.ArgumentParser()
    add_client_parser(parser.add_subparsers())
    return parser.parse_args(["client", *args])


async def test_cli_contract_and_parent_options(tmp_path, monkeypatch):
    monkeypatch.setenv("YUKI_CLIENT_STATE", str(tmp_path / "state.db"))
    monkeypatch.setenv("YUKI_CLIENT_ENTRY_BINDING", "base")
    monkeypatch.setenv("YUKI_CLIENT_URL", "https://client.invalid")
    monkeypatch.delenv("YUKI_CLIENT_TOKEN", raising=False)
    monkeypatch.delenv("YUKI_CLIENT_CODE", raising=False)
    output = tmp_path / "openapi.json"
    assert await client_command(parse("openapi", "--output", str(output))) == 0
    assert hashlib.sha256(output.read_bytes()).hexdigest() == SHA256
    assert json.loads(output.read_bytes())["info"]["x-yuki-api-revision"] == 21
    args = parse("send", "你好", "--draft")
    assert (args.url, args.entry_binding, args.token_env, args.state) == (
        "https://client.invalid", "base", "YUKI_CLIENT_TOKEN", tmp_path / "state.db")
    with pytest.raises(ValueError, match="device_token_missing"):
        await client_command(args)
    assert parse("pair", "--label", "desktop").code_env == "YUKI_CLIENT_CODE"
    with pytest.raises(ValueError, match="pairing_code_missing"):
        await client_command(parse("pair", "--label", "desktop"))
    override = parse("--url", "http://127.0.0.1", "--token-env", "FIXTURE", "--entry-binding", "e2",
                     "--state", str(tmp_path / "other"), "me")
    assert override.entry_binding == "e2" and override.token_env == "FIXTURE"


async def test_interrupted_post_is_queried_over_http(tmp_path):
    calls = []
    found = False
    mismatch = False
    identity = str(uuid4())

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            if self.headers.get("X-Yuki-Entry") != "base":
                self.send_error(403)
                return
            if self.path.endswith("/me"):
                data = dict(binding_id="base", request_person_id="person", conversation_id="room")
            else:
                assert self.path.endswith("/requests/" + identity)
                body = {"text": "你好", "attachments": []}
                expected = json.dumps(["message", "room", body], sort_keys=True, separators=(",", ":"))
                data = dict(found=found, target="different" if mismatch else "room", operation_kind="message",
                            payload_hash=hashlib.sha256(expected.encode()).hexdigest(), turn={"state": "ended"})
            raw = json.dumps({"data": data}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            calls.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.close_connection = True

    service = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=service.serve_forever, daemon=True)
    thread.start()
    path = tmp_path / "owner.db"
    url = "http://127.0.0.1:" + str(service.server_port)
    client = PersonalClient(url, "dummy-device", Outbox(path), entry_binding_id="base")
    try:
        await client.prepare_message(" 你好 ", request_id=identity)
        assert not calls and client.outbox.get(identity)["state"] == "draft"
        assert os.stat(path).st_mode & 0o777 == 0o600
        with pytest.raises(ValueError, match="request_conflict"):
            await client.prepare_message("new text", request_id=identity)
        with pytest.raises(httpx.TransportError):
            await client.submit(identity)
        await client.close()
        client = PersonalClient(url, "replacement-device", Outbox(path), entry_binding_id="base")
        with pytest.raises(ClientProblem, match="outcome_unknown"):
            await client.submit(identity)
        found, mismatch = True, True
        with pytest.raises(ClientProblem, match="request_conflict"):
            await client.resolve(identity)
        mismatch = False
        assert (await client.submit(identity))["state"] == "result"
        assert calls == [("/client/v1/messages", dict(request_id=identity, text="你好", attachments=[]))]
        assert b"dummy-device" not in path.read_bytes() and b"replacement-device" not in path.read_bytes()
        with pytest.raises(ValueError):
            client.outbox.bind(url, "other", binding_id="base", conversation_id="room")
    finally:
        await client.close()
        service.shutdown()
        service.server_close()
        thread.join()


async def test_public_meta_has_no_authority(tmp_path):
    data = dict(api_revision=21, connector_protocol=5, server_version="4.2.1", server_revision=None,
                capabilities=["chat"], min_client={}, character={})

    def respond(request):
        assert request.url.path == "/client/v1/meta" and "authorization" not in request.headers
        return httpx.Response(200, json={"data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = PersonalClient("https://client.invalid", "dummy", Outbox(tmp_path / "state"), http=http)
        assert (await client.meta())["server_revision"] is None
        data["server_revision"] = data["server_version"]
        with pytest.raises(ClientProblem):
            await client.meta()
        data.update(server_revision=None, connector_protocol=4)
        with pytest.raises(ClientProblem):
            await client.meta()
