"""The environment plugin between a stand-in of the Host and a stand-in that records the Manager's socket."""
import asyncio
import json
import os
import sys
import tempfile
import tomllib
from base64 import b64decode, b64encode
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from tests.unit.test_terminal_environment import manager_at
from yuki.sandbox.host_bridge import RESULT_BYTES, Bridge, HostRefused, OutcomeUnknown, encoded, fit

DECLARATIONS = Path(__file__).resolve().parents[1] / "deploy/yuki-plugins.toml"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 200
LOST = object()


class Host:
    """What the Rust Host answers to the plugin's callbacks: one Work, one selected file, published parts."""

    def __init__(self, *, denied=(), source=b"", scope=None):
        self.denied, self.source, self.asked, self.stored = set(denied), source, [], {}
        self.scope = scope or {"mode": "launch", "work_id": "work-a", "run_id": None}

    async def ask(self, method, params):
        self.asked.append((method, params))
        if method in self.denied:
            raise HostRefused(method)
        if method == "terminal.scope":
            return self.scope
        if method == "terminal.bind":
            assert params["request_id"] == params["handle"]
            return {"request_id": params["request_id"], "run_id": params["run_id"]}
        if method == "media.open":
            assert 1 <= params["length"] <= 16384
            part = self.source[params["offset"]:params["offset"] + params["length"]]
            return {"version": sha256(self.source).hexdigest(), "total": len(self.source), "offset": params["offset"],
                    "mime": "application/octet-stream", "bytes": b64encode(part).decode(),
                    "done": params["offset"] + len(part) == len(self.source)}
        assert method == "media.publish"
        part, held = b64decode(params["bytes"]), self.stored.setdefault(params["key"], bytearray())
        assert params["offset"] == len(held) and 0 < len(part) <= 16384
        held.extend(part)
        if len(held) < params["size"]:
            return {"complete": False, "artifact_id": None, "version": None, "next_offset": len(held)}
        assert sha256(held).hexdigest() == params["digest"]
        return {"complete": True, "artifact_id": "picture-1", "version": params["digest"], "next_offset": len(held)}


@asynccontextmanager
async def recorded(answers, host=None):
    """The bridge on a Manager that records each request and gives the method's scripted answers in turn."""
    seen, host = [], host or Host()

    async def serve(reader, writer):
        line = await reader.readline()
        if line:
            request = json.loads(line)
            seen.append(request)
            answer = answers[request["method"]].pop(0)
            if request["method"] == "workspace_write" and answer is not LOST:
                writer.write(b'{"ready":true}\n')
                await writer.drain()
                try:
                    request["bytes"] = await reader.readexactly(request["args"]["size"])
                except asyncio.IncompleteReadError as short:
                    request["bytes"], answer = short.partial, LOST
            if answer is not LOST:
                writer.write(json.dumps(answer).encode() + b"\n")
                await writer.drain()
        writer.close()

    with tempfile.TemporaryDirectory() as folder:
        socket = Path(folder) / "m"
        async with await asyncio.start_unix_server(serve, socket):
            yield Bridge(socket, host.ask), seen, host


def call(name, handle="handle-1", **arguments):
    return {"handle": handle, "operation": "op", "parent": None, "ordinal": None, "revision": "r",
            "name": name, "arguments": arguments}


async def test_command_is_sent_once_under_its_handle_and_bound_to_its_work():
    run = {"run_id": "run-1", "status": "queued", "pending": True, "output": "", "cursor": 0, "next_cursor": 0}
    page = {**run, "status": "running", "output": "hi", "next_cursor": 2, "completion": {"status": "x"}}
    answers = {"terminal_exec": [run], "terminal_read": [page], "terminal_control": [{"run_id": "run-1", "pending": True}]}
    async with recorded(answers) as (bridge, seen, host):
        started = await bridge.call(call("terminal_exec", command="echo hi", on_finish="keep"))
        assert started == {"ok": True, "data": run}
        read = await bridge.call(call("terminal_read", "handle-2", run_id="run-1", cursor=0, wait_seconds=0))
        assert read["data"] == {key: value for key, value in page.items() if key != "completion"}
        await bridge.call(call("terminal_control", "handle-3", run_id="run-1", action="input", text="y\n"))
    assert seen == [
        {"method": "terminal_exec", "request_id": "handle-1",
         "args": {"command": "echo hi", "env": {"YUKI_WORK_ID": "work-a"}}},
        {"method": "terminal_read", "request_id": "handle-2", "args": {"run_id": "run-1", "cursor": 0, "wait_seconds": 0}},
        {"method": "terminal_control", "request_id": "handle-3",
         "args": {"run_id": "run-1", "action": "input", "text": "y\n"}},
    ]
    assert [method for method, _ in host.asked] == ["terminal.scope", "terminal.bind", "terminal.scope", "terminal.scope"]
    assert host.asked[1][1] == {"handle": "handle-1", "request_id": "handle-1", "run_id": "run-1"}


async def test_command_of_a_turn_without_a_work_names_none():
    run = {"run_id": "run-1", "status": "queued", "pending": True}
    scope = {"mode": "launch", "execution": "turn-1", "work_id": "turn-1", "run_id": None}
    async with recorded({"terminal_exec": [run]}, Host(scope=scope)) as (bridge, seen, host):
        assert await bridge.call(call("terminal_exec", command="echo hi")) == {"ok": True, "data": run}
    assert seen == [{"method": "terminal_exec", "request_id": "handle-1", "args": {"command": "echo hi"}}]
    assert host.asked[1] == ("terminal.bind", {"handle": "handle-1", "request_id": "handle-1", "run_id": "run-1"})


@pytest.mark.parametrize("policy", ["wait", "keep", "close"])
async def test_finish_policy_stays_with_the_host(policy):
    run = {"run_id": "run-1", "status": "queued", "pending": True}
    scope = {"mode": "launch", "execution": "turn-1", "work_id": "work-a", "run_id": None}
    async with recorded({"terminal_exec": [run]}, Host(scope=scope)) as (bridge, seen, _):
        assert (await bridge.call(call("terminal_exec", command="top", tty=True, on_finish=policy)))["ok"]
    assert seen[0]["args"] == {"command": "top", "tty": True, "env": {"YUKI_WORK_ID": "work-a"}}


async def test_command_goes_only_to_the_manager_the_host_means():
    run = {"run_id": "run-1", "status": "queued", "pending": True, "manager": "first"}
    other = {"error": "environment_replaced", "retryable": False, "admitted": False, "manager": "second"}
    async with recorded({"terminal_exec": [run, other]}) as (bridge, seen, host):
        taken = await bridge.call(call("terminal_exec", command="echo hi", manager="first"))
        refused = await bridge.call(call("terminal_exec", "handle-2", command="echo hi", manager="first"))
    assert [(frame["manager"], sorted(frame["args"])) for frame in seen] == [("first", ["command", "env"])] * 2
    assert taken == {"ok": True, "data": run}
    assert (refused["ok"], refused["error"]) == (False, "environment_replaced")
    assert (refused["data"]["admitted"], refused["data"]["manager"]) == (False, "second")
    assert [method for method, _ in host.asked] == ["terminal.scope", "terminal.bind", "terminal.scope"]


async def test_command_with_secrets_is_never_relayed():
    async with recorded({}) as (bridge, seen, host):
        refused = await bridge.call(call("terminal_exec", command="true", secrets=["DEMO_TOKEN"]))
        assert (refused["ok"], refused["error"]) == (False, "secret_owner_required")
    assert seen == [] and host.asked == []


async def test_command_outside_its_work_is_refused_before_the_manager():
    async with recorded({}, Host(denied=["terminal.scope"])) as (bridge, seen, _):
        for name in ("terminal_exec", "terminal_read", "terminal_control"):
            assert (await bridge.call(call(name, run_id="run-1")))["error"] == "permission_denied"
        for name, argument in (("terminal_exec", "device_id"), ("workspace_copy", "to_device"),
                               ("workspace_media_read", "device_id")):
            refused = await bridge.call(call(name, **{argument: "mine"}))
            assert (refused["ok"], refused["error"]) == (False, "device_offline")
    assert seen == []


async def test_lost_command_answer_is_looked_up_and_never_sent_again():
    answers = {"terminal_exec": [LOST, LOST], "terminal_control": [LOST],
               "get_code_run_by_request": [{"run_id": "run-1", "status": "running", "pending": True},
                                           {"error": "unknown_request"}]}
    async with recorded(answers) as (bridge, seen, host):
        assert (await bridge.call(call("terminal_exec", command="date")))["data"]["run_id"] == "run-1"
        assert host.asked[-1][0] == "terminal.bind"
        with pytest.raises(OutcomeUnknown):
            await bridge.call(call("terminal_exec", "handle-2", command="date"))
        with pytest.raises(OutcomeUnknown):
            await bridge.call(call("terminal_control", "handle-3", run_id="run-1", action="cancel"))
    assert [(r["method"], r["request_id"]) for r in seen] == [
        ("terminal_exec", "handle-1"), ("get_code_run_by_request", "handle-1"),
        ("terminal_exec", "handle-2"), ("get_code_run_by_request", "handle-2"), ("terminal_control", "handle-3")]


async def test_absent_manager_is_unavailable_and_not_unknown(tmp_path):
    host = Host(source=b"x")
    bridge = Bridge(tmp_path / "absent", host.ask)
    copy = {"source_key": "artifact:a", "destination": "b", "media": {"artifact_id": "a"}, "purpose": "copy"}
    for request in (call("terminal_exec", command="true"), call("terminal_read", run_id="run-1"),
                    call("environment_status"), call("computer_action", action="click", x=1, y=1),
                    call("browser_action", action="open", url="https://example.com"), call("workspace_copy", **copy)):
        answer = await bridge.call(request)
        assert (answer["ok"], answer["error"]) == (False, "sandbox_unavailable"), request["name"]


async def test_a_command_that_was_not_sent_says_so_itself(tmp_path):
    absent = await Bridge(tmp_path / "absent", Host().ask).call(call("terminal_exec", command="true"))
    async with recorded({}, Host(denied=["terminal.scope"])) as (bridge, _, _):
        denied = await bridge.call(call("terminal_exec", command="true"))
        away = await bridge.call(call("terminal_exec", command="true", device_id="mine"))
    refusal = {"error": "environment_unavailable", "retryable": False, "admitted": False}
    async with recorded({"terminal_exec": [refusal, {"error": "idempotency_conflict"}]}) as (bridge, _, _):
        early = await bridge.call(call("terminal_exec", command="true"))
        taken = await bridge.call(call("terminal_exec", command="true"))
    assert [answer["data"]["admitted"] for answer in (absent, denied, away, early)] == [False] * 4
    assert taken["error"] == "idempotency_conflict" and "admitted" not in taken.get("data", {})


async def test_a_failed_look_at_a_command_does_not_say_that_it_never_ran(tmp_path):
    bridge = Bridge(tmp_path / "absent", Host().ask)
    read = await bridge.call(call("terminal_read", run_id="run-1"))
    assert read["data"]["message"] == "这次读取没有结果，不代表原命令失败"
    ended = {"run_id": "run-1", "status": "failed", "pending": False, "exit_code": -15, "error": "timeout",
             "output": "half", "next_cursor": 4}
    async with recorded({"terminal_read": [ended]}) as (bridge, _, _):
        read = await bridge.call(call("terminal_read", run_id="run-1"))
    assert read == {"ok": False, "error": "timeout", "data": {k: v for k, v in ended.items() if k != "error"}}


async def test_original_manager_keeps_one_run_for_one_handle(tmp_path):
    manager = manager_at(tmp_path)
    try:
        with tempfile.TemporaryDirectory() as folder:
            socket = Path(folder) / "m"
            async with await asyncio.start_unix_server(manager.serve, socket):
                bridge = Bridge(socket, Host().ask)
                key = str(uuid4())
                first = await bridge.call(call("terminal_exec", key, command="printf kept", tty=True))
                again = await bridge.call(call("terminal_exec", key, command="printf kept", tty=True))
                assert first["data"]["run_id"] == again["data"]["run_id"] and manager.queue.qsize() == 1
                other = await bridge.call(call("terminal_exec", key, command="printf other"))
                assert (other["ok"], other["error"]) == (False, "idempotency_conflict")
    finally:
        await manager.close()


@pytest.mark.parametrize("unit", ["\x1b", "茶", "a", '"'])
def test_long_page_is_cut_where_the_next_read_goes_on(unit):
    text = unit * (32768 // len(unit.encode()))
    size = len(text.encode())
    page = fit({"run_id": "r", "output": text, "cursor": 100, "next_cursor": 100 + size, "truncated": False})
    assert encoded(page) <= RESULT_BYTES
    kept = page["next_cursor"] - 100
    assert text.encode()[:kept].decode() == page["output"] and page["output"]
    assert page["truncated"] is (kept < size)


def test_large_status_names_what_it_left_out():
    page = fit({"ready": True, "runs": [{"run_id": str(n), "note": "x" * 200} for n in range(1000)]})
    assert encoded(page) <= RESULT_BYTES
    assert page["ready"] is True and page["omitted"] == {"runs": 1000 - len(page["runs"])}


async def test_copy_reads_its_receipt_before_the_source():
    source = os.urandom(150_001)
    digest = sha256(source).hexdigest()
    done = {"path": "/workspace/b", "size": len(source), "sha256": digest}
    media = {"media": {"artifact_id": "a", "version": digest}, "purpose": "copy", "source_key": "artifact:a",
             "destination": "b"}
    answers = {"workspace_copy": [done], "workspace_write": [done],
               "workspace_copy_result": [{"found": False}, {"found": True, "result": done}]}
    async with recorded(answers, Host(source=source)) as (bridge, seen, host):
        plain = await bridge.call(call("workspace_copy", path="a", source_key="path:a", destination="b"))
        assert plain == {"ok": True, "data": done} and host.asked == []
        assert (await bridge.call(call("workspace_copy", "handle-2", **media)))["data"] == done
        opened = len(host.asked)
        assert (await bridge.call(call("workspace_copy", "handle-2", **media)))["data"] == done
        assert len(host.asked) == opened, "a receipt is answered without reading the source"
    assert seen[0]["args"] == {"path": "a", "source_key": "path:a", "destination": "b", "expected_version": None}
    write = next(r for r in seen if r["method"] == "workspace_write")
    assert write["bytes"] == source and write["request_id"] == "handle-2"
    assert write["args"] == {"source_key": "artifact:a", "destination": "b", "size": len(source), "sha256": digest}


async def test_unconfirmed_copy_is_unknown_and_an_unreadable_source_writes_nothing():
    media = {"media": {"event": 3, "slot": 0}, "purpose": "copy", "source_key": "attachment:3:0", "destination": "b"}
    unknown = {"error": "file_mutation_unknown_read_current_version", "uncertain": True}
    answers = {"workspace_copy": [LOST], "workspace_copy_result": [{"found": True, "result": unknown}]}
    async with recorded(answers) as (bridge, _, _):
        for request in (call("workspace_copy", path="a", source_key="path:a", destination="b"),
                        call("workspace_copy", "handle-2", **media)):
            with pytest.raises(OutcomeUnknown):
                await bridge.call(request)
    answers = {"workspace_copy_result": [{"found": False}]}
    async with recorded(answers, Host(denied=["media.open"])) as (bridge, seen, _):
        assert (await bridge.call(call("workspace_copy", **media)))["error"] == "artifact_unavailable"
        assert [r["method"] for r in seen] == ["workspace_copy_result"]


async def test_screen_picture_is_published_in_parts():
    image = {"base64": b64encode(PNG).decode(), "media_type": "image/png", "width": 4, "height": 4}
    answers = {"computer_action": [{"windows": [], "image": image}, {"done": True, "image": image}]}
    args = {"action": "screenshot", "owner": "work-a", "max_dimension": 1568, "max_pixels": 1150000}
    async with recorded(answers) as (bridge, seen, host):
        shot = await bridge.call(call("computer_action", **args))
        assert shot == {"ok": True, "data": {"windows": [], "images": [
            {"artifact_id": "picture-1", "version": sha256(PNG).hexdigest()}]}}
        assert bytes(host.stored["screen"]) == PNG
        assert seen == [{"method": "computer_action", "args": args, "request_id": "handle-1"}]
        host.denied.add("media.publish")
        clicked = await bridge.call(call("computer_action", "handle-2", action="click", x=1, y=1))
        assert clicked == {"ok": True, "data": {"done": True, "media_error": "image_unavailable"}}


async def test_missing_display_or_browser_is_said_and_a_lost_input_is_unknown():
    answers = {"computer_action": [{"error": "display_unavailable", "message": "这个环境没有桌面画面。"}, LOST, LOST],
               "browser_action": [{"error": "browser_unavailable", "message": "这个环境没有安装浏览器。"}]}
    async with recorded(answers) as (bridge, seen, _):
        assert await bridge.call(call("computer_action", action="screenshot")) == {
            "ok": False, "error": "display_unavailable", "data": {"message": "这个环境没有桌面画面。"}}
        assert await bridge.call(call("browser_action", "handle-2", action="open", url="https://example.com")) == {
            "ok": False, "error": "browser_unavailable", "data": {"message": "这个环境没有安装浏览器。"}}
        with pytest.raises(OutcomeUnknown):
            await bridge.call(call("computer_action", "handle-3", action="click", x=1, y=1))
        read = await bridge.call(call("computer_action", "handle-4", action="screenshot"))
        assert (read["ok"], read["error"]) == (False, "sandbox_unavailable")
    assert len(seen) == 4


async def test_installed_process_speaks_the_plugin_wire():
    """The declared command itself, against the SDK's own peer: status, an absent Manager and forgetting."""
    from yuki_plugin_sdk.connection import Binding, Peer
    from yuki_plugin_sdk.host import SCHEMA

    declared = tomllib.loads(DECLARATIONS.read_text(encoding="utf-8"))["plugins"][0]
    assert declared["erasure_args"] == declared["args"] and declared["env"] == ["YUKI_ENV_MANAGER_SOCKET"]
    grants = ["forget.owner", "tool.call"]
    binding = {"namespace": declared["namespace"], "grants": grants, "manifest_revision": "a" * 64,
               "declarations": [{"kind": "tool", "name": tool["name"], "revision": 1} for tool in declared["tools"]]}

    async def talk(socket, frames):
        env = {"YUKI_PLUGIN_BINDING": json.dumps(binding), "YUKI_ENV_MANAGER_SOCKET": str(socket),
               "PYTHONPATH": os.environ["PYTHONPATH"], "PYTHONDONTWRITEBYTECODE": "1"}
        process = await asyncio.create_subprocess_exec(
            sys.executable, *declared["args"], env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)

        def send(frame):
            process.stdin.write(json.dumps(frame).encode() + b"\n")

        try:
            async with asyncio.timeout(15):
                welcome = Peer(Binding.from_json(binding)).receive((await process.stdout.readline()).strip()).reply
                welcome["result"]["method_revisions"] += [
                    {"name": name, "revision": rule["revision"]} for name, rule in SCHEMA["methods"].items()
                    if rule["grant"] in grants]
                welcome["result"]["host_schema_revision"] = SCHEMA["schema_revision"]
                send(welcome)
                for frame in frames:
                    send(frame)
                answers = [json.loads(await process.stdout.readline()) for _ in frames]
                process.stdin.close()
                assert await process.wait() == 0
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        return {answer["id"]: answer for answer in answers}

    status = {"jsonrpc": "2.0", "id": "host-1", "method": "tool.call", "params": call("environment_status")}
    forget = {"jsonrpc": "2.0", "id": "host-2", "method": "forget.request",
              "params": {"key": "erase-1", "watermark": 7, "sources": [1, 2]}}
    async with recorded({"environment_status": [{"ready": True, "runtime": "runsc"}]}) as (bridge, _, _):
        answered = await talk(bridge.client.socket, [status, forget])
        assert answered["host-1"]["result"] == {"ok": True, "data": {"ready": True, "runtime": "runsc"}}
        proof = answered["host-2"]["result"]
        assert (proof["key"], proof["watermark"]) == ("erase-1", 7) and proof["proof"]
        absent = await talk(bridge.client.socket.with_name("absent"), [status, forget])
        assert absent["host-1"]["result"]["error"] == "sandbox_unavailable"
        assert absent["host-2"]["result"] == proof
