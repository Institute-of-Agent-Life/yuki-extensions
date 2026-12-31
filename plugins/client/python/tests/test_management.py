"""The management half of the `yuki` command, against a loopback HTTP Host and a recording `yuki-core`."""

import errno
import fcntl
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID

import core_commands
import pytest

from yuki.__main__ import main

CREDENTIAL = "management-credential-for-tests-0000"
PERSON = "00000000-0000-4000-8000-000000000001"
SECRET = "value-that-must-stay-private"


class Host:
    """Answers each (method, path) with a prepared (status, body) and records what it was sent."""

    def __init__(self):
        self.answers, self.requests, self.redirect = {}, [], None
        host = self

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                url = urlsplit(self.path)
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                host.requests.append(
                    {
                        "method": self.command,
                        "path": url.path,
                        "query": dict(parse_qsl(url.query, keep_blank_values=True)),
                        "body": json.loads(raw) if raw else None,
                        "authorization": self.headers.get("Authorization"),
                    }
                )
                status, body = host.answers.get(
                    (self.command, url.path), (404, {"problem": {"code": "not_found", "message": "missing"}})
                )
                data = json.dumps(body).encode()
                self.send_response(302 if host.redirect else status)
                if host.redirect:
                    self.send_header("Location", host.redirect)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PATCH = do_PUT = answer

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def reply(self, method, path, data, status=200):
        self.answers[method, "/admin/v1/" + path] = (status, {"data": data} if status < 400 else data)


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for name in (
        "DATABASE_URL",
        "MODEL_PROFILES_FILE",
        "ONEBOT_ACCESS_TOKEN",
        "YUKI_CORE_BIN",
        "YUKI_CORE_DATA",
        "YUKI_SETUP_BIN",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")


@pytest.fixture
def host(monkeypatch):
    host = Host()
    monkeypatch.setenv("ADMIN_API_URL", host.url)
    monkeypatch.setenv("YUKI_CONTROL_CREDENTIAL", CREDENTIAL)
    yield host
    host.server.shutdown()
    host.server.server_close()


def receipt(**more):
    return {"success": True, "resource_id": "x", "revision": 2, "operation": None, **more}


def shown(capsys):
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    ("argv", "path", "query"),
    [
        (["health"], "health", {}),
        (["character", "show"], "character", {}),
        (["character", "soul", "show"], "character/soul", {}),
        (["operation", "abc"], "operations/abc", {}),
        (
            ["trace", "turn", "t1", "--content", "--limit", "5"],
            "traces/turn/t1",
            {"after": "0", "limit": "5", "content": "true"},
        ),
        (["person", "list"], "persons", {"after": "", "limit": "100"}),
        (["person", "show", PERSON], f"persons/{PERSON}", {}),
        (
            ["binding", "list", "--person", PERSON, "--account", "7"],
            "bindings",
            {"after": "", "limit": "100", "person_id": PERSON, "external_account_id": "7"},
        ),
        (["presence", "show", "p1"], "presences/p1", {}),
        (["work", "list", "--state", "active"], "works", {"after": "", "limit": "100", "state": "active"}),
        (["model", "show"], "models", {}),
    ],
)
def test_admin_reads(host, capsys, argv, path, query):
    host.reply("GET", path, {"値": "原樣"})
    assert main(["admin", *argv]) == 0
    assert shown(capsys) == {"値": "原樣"}
    assert [(r["path"], r["query"], r["authorization"]) for r in host.requests] == [
        ("/admin/v1/" + path, query, "Bearer " + CREDENTIAL)
    ]


@pytest.mark.parametrize(
    ("argv", "path", "body"),
    [
        (["person", "create", "--display-name", "Ann"], "persons", {"expected_revision": 0, "display_name": "Ann"}),
        (["person", "disable", "a", "--revision", "3"], "persons/a/disable", {"expected_revision": 3}),
        (["person", "forget", "a"], "persons/a/forget", {}),
        (["person", "merge", "a", "--to-person", "b"], "persons/a/merge", {"to_person": "b"}),
        (["person", "rename", "a", "新名"], "persons/a/rename", {"display_name": "新名"}),
        (
            ["person", "superuser", "grant", "a", "--revision", "3"],
            "persons/a/superuser/grant",
            {"expected_revision": 3},
        ),
        (
            ["binding", "attach", "--person", "a", "--platform", "qq", "--account", "7", "--revision", "0"],
            "persons/a/bindings",
            {"expected_revision": 0, "platform": "qq", "external_account_id": "7", "display_name": ""},
        ),
        (["binding", "unbind", "b", "--revision", "1"], "bindings/b/unbind", {"expected_revision": 1}),
        (["binding", "transfer", "b", "--to-person", "a"], "bindings/b/transfer", {"to_person": "a"}),
        (
            ["presence", "register", "--platform", "qq", "--account", "8", "--revision", "0"],
            "presences",
            {
                "expected_revision": 0,
                "platform": "qq",
                "external_account_id": "8",
                "display_name": "",
                "expected_assignment_id": None,
            },
        ),
        (
            ["presence", "ingest", "p", "off", "--revision", "2"],
            "presences/p",
            {"expected_revision": 2, "ingest_eligible": False},
        ),
        (["presence", "enable", "p", "--revision", "2"], "presences/p", {"expected_revision": 2, "enabled": True}),
        (["presence", "unregister", "p", "--revision", "2"], "presences/p/unregister", {"expected_revision": 2}),
        (["client", "pair", "--person", "a"], "persons/a/client-pair", {"purpose": "chat"}),
        (["client", "revoke", "d"], "devices/d/revoke", {}),
        (["work", "cancel", "w", "--revision", "4"], "works/w/cancel", {"expected_revision": 4}),
    ],
)
def test_admin_writes(host, capsys, argv, path, body):
    host.reply("POST", path, receipt())
    assert main(["admin", *argv]) == 0
    assert shown(capsys) == receipt()
    sent = host.requests[0]["body"]
    UUID(sent.pop("request_id"))
    assert sent == body


def test_character_and_soul_writes(host, tmp_path):
    host.reply("PATCH", "character", receipt())
    host.reply("PUT", "character/soul", receipt())
    host.reply("GET", "character/soul", {"revision": "r1"})
    (tmp_path / "SOUL.md").write_text("我是谁\n", encoding="utf-8")
    fixed = "11111111-1111-4111-8111-111111111111"
    assert main(["admin", "character", "update", "--bio", "", "--revision", "1", "--request-id", fixed]) == 0
    assert main(["admin", "character", "soul", "set", "SOUL.md", "--request-id", fixed]) == 0
    assert [r["body"] for r in host.requests] == [
        {"request_id": fixed, "expected_revision": 1, "bio": ""},
        None,
        {"request_id": fixed, "content": "我是谁\n", "expected_revision": "r1"},
    ]


def test_model_secret_comes_from_the_environment_and_is_not_shown(host, capsys, monkeypatch):
    monkeypatch.setenv("NEW_KEY", SECRET)
    host.reply("POST", "models/secrets", receipt())
    argv = ["admin", "model", "secret", "set", "LLM_API_KEY", "--revision", "1", "--from-env"]
    assert main([*argv, "NEW_KEY"]) == 0
    sent = host.requests[0]["body"]
    assert (sent["name"], sent["value"]) == ("LLM_API_KEY", SECRET)
    # A Host that echoed the value in a refusal must not make the command print it.
    host.reply("POST", "models/secrets", {"detail": SECRET}, status=422)
    assert main([*argv, "NEW_KEY"]) == 1
    shown_text = capsys.readouterr()
    assert SECRET not in shown_text.out + shown_text.err
    with pytest.raises(SystemExit, match="指定的环境变量不存在"):
        main([*argv, "ABSENT_KEY"])
    assert len(host.requests) == 2


def test_semantic_use_edits_the_document_the_host_returned(host, monkeypatch):
    monkeypatch.setenv("JEV", SECRET)
    host.reply("GET", "models", {"document": {"schema_version": 1, "profiles": {}, "routes": {}}})
    host.reply("POST", "models/apply", receipt())
    use = ["admin", "model", "semantic", "use", "--revision", "5", "--request-model", "m"]
    assert main([*use, "--provider", "jev", "--from-env", "JEV"]) == 0
    sent = host.requests[-1]["body"]
    assert sent["api_keys"] == {"SEMANTIC_PARTICIPATION_API_KEY": SECRET}
    section = sent["document"]["semantic_observation"]
    assert section["connections"][section["route"]]["endpoint"] == "https://api.typesafe.ai/v1/systemone"
    with pytest.raises(SystemExit, match="semantic_endpoint_required"):
        main([*use, "--provider", "custom"])


def test_a_refusal_prints_only_what_is_known_to_be_safe(host, capsys, monkeypatch):
    monkeypatch.setenv("NEW_KEY", SECRET)
    argv = ["admin", "model", "secret", "set", "LLM_API_KEY", "--revision", "1", "--from-env", "NEW_KEY"]
    argv += ["--request-id", PERSON]
    for code, message, seen in (
        ("version_conflict", f"rejected {SECRET}", "HTTP 409）：version_conflict；request_id " + PERSON),
        (SECRET, "", "HTTP 409）；request_id " + PERSON),
        ([SECRET], None, "HTTP 409）；request_id " + PERSON),
    ):
        problem = {"code": code, "message": message}
        host.reply("POST", "models/secrets", {"problem": problem}, status=409)
        assert main(argv) == 1
        output = capsys.readouterr()
        assert SECRET not in output.out + output.err and output.err.strip().endswith(seen)
    host.reply("GET", "models", {"problem": {"code": "forbidden", "message": SECRET}}, status=403)
    assert main(["model", "routes"]) == 1
    assert capsys.readouterr().err == "Host 拒绝了请求（HTTP 403）：forbidden\n"


def test_an_error_of_the_core_is_not_repeated(core, capsys):
    status = ("operator", "memory", "resident", "status")
    quoted = f'TOML parse error at line 3, column 9\n  |\n3 | token = "{SECRET}\n  |         ^\ninvalid basic string'
    for text in (quoted, f"data directory writer unavailable: {SECRET}", SECRET):
        core.reply(*status, value=text, ok=False)
        assert main(["memory", "resident", "status"]) == 1
        output = capsys.readouterr()
        assert SECRET not in output.out + output.err and output.err.startswith("yuki-core：")
    # Words that look like the system's are not: only the number is used.
    core.reply(*status, value=f"Private Customer Notes (os error {errno.EIO})", ok=False)
    assert main(["memory", "resident", "status"]) == 1
    output = capsys.readouterr().err
    assert "Customer" not in output and os.strerror(errno.EIO) in output
    for reason in (
        f'invalid type: string "{SECRET}"',
        f"unavailable_fact: {SECRET}",
        f"owner_invalid: space:{SECRET}",
        f"not_in_run: private:{SECRET}",
        f"{SECRET} (os error 5)",
    ):
        core.refuse("operator", "memory", "resident", "set", reason=reason)
        assert main(["memory", "resident", "set", "--self", "--facts", "1"]) == 1
        output = capsys.readouterr()
        assert SECRET not in output.out + output.err and json.loads(output.out)["error"]
    core.refuse("operator", "memory", "resident", "set", reason="facts not eligible for this owner: 3,4")
    assert main(["memory", "resident", "set", "--self", "--facts", "3,4"]) == 1
    assert shown(capsys)["error"] == "facts not eligible for this owner: 3,4"


def test_refusals_and_lost_answers(host, capsys, monkeypatch):
    host.reply(
        "POST", "persons/a/enable", {"problem": {"code": "version_conflict", "message": "stale"}}, status=409
    )
    enable = ["admin", "person", "enable", "a", "--revision", "1"]
    assert main(enable) == 1
    assert "version_conflict" in capsys.readouterr().err
    host.reply("POST", "persons/a/enable", {}, status=503)
    assert main([*enable, "--request-id", PERSON]) == 1
    assert f"query `admin operation {PERSON}`" in capsys.readouterr().err
    monkeypatch.delenv("YUKI_CONTROL_CREDENTIAL")
    seen = len(host.requests)
    assert main(enable) == 1
    assert "YUKI_CONTROL_CREDENTIAL is required" in capsys.readouterr().err
    assert len(host.requests) == seen


def test_plugin_commands(host, capsys, tmp_path):
    host.reply("GET", "plugins/demo", {"plugin_id": "demo", "revision": 9})
    # The Host's plugin receipts have no `success` field.
    settled = {"resource_id": "demo", "revision": 10, "effective_state": {"status": "approved"}}
    for action in ("approve", "enable"):
        host.reply("POST", f"plugins/demo/actions/{action}", settled)
    host.reply("POST", "plugins/yuki/actions/discover", settled)
    host.reply("POST", "plugins/demo/configuration", settled)
    host.reply("GET", "plugins/demo/configuration", {"values": {}})
    host.reply("POST", "plugin-outbox/4/retry", settled)
    (tmp_path / "values.json").write_text(json.dumps({"scope_type": "global", "values": {"a": 1}}))
    for argv in (
        ["inspect", "demo"],
        ["discover"],
        ["approve", "demo", "--permission", "x", "--permission", "y"],
        ["enable", "demo"],
        ["configuration", "demo", "--scope", "user", "--owner", PERSON],
        ["configure", "demo", "values.json", "--revision", "2"],
        ["retry-outbox", "4", "--revision", "1"],
    ):
        assert main(["plugin", *argv]) == 0, argv
    posts = [(r["path"].removeprefix("/admin/v1/"), r["body"]) for r in host.requests if r["method"] == "POST"]
    for _, body in posts:
        UUID(body.pop("request_id"))
    assert posts == [
        ("plugins/yuki/actions/discover", {"expected_revision": 0}),
        ("plugins/demo/actions/approve", {"expected_revision": 9, "permissions": ["x", "y"]}),
        ("plugins/demo/actions/enable", {"expected_revision": 9}),
        ("plugins/demo/configuration", {"expected_revision": 2, "scope_type": "global", "values": {"a": 1}}),
        ("plugin-outbox/4/retry", {"expected_revision": 1}),
    ]
    assert {"scope_type": "user", "owner_id": PERSON} in [r["query"] for r in host.requests]


MANIFEST = """id = "com.example.small"
name = "Small"
version = "0.1.0"
description = "A plugin with nothing in it"
entrypoint = "small:Small"
plugin_api = "10.0"
yuki_requires = ">=4.0.0,<5.0"
permissions = []
"""
PLUGIN = """from yuki_plugin_sdk.plugin import Plugin


class Small(Plugin):
    async def register(self, registrar):
        {body}
"""


def test_local_plugin_commands_need_no_host(capsys, monkeypatch, tmp_path):
    folder = tmp_path / "com.example.small"
    folder.mkdir()
    (folder / "plugin.toml").write_text(MANIFEST)
    (folder / "small.py").write_text(PLUGIN.format(body="pass"))
    assert main(["plugin", "validate", str(folder)]) == 0
    assert (manifest := shown(capsys))["id"] == "com.example.small" and manifest["plugin_api"] == "10.0"
    assert main(["plugin", "test", str(folder)]) == 0
    report = shown(capsys)
    checks = ["manifest", "permissions", "entrypoint", "register", "start", "stop"]
    assert (report["passed"], report["checks"], report["error_category"]) == (True, checks, None)
    (folder / "small.py").write_text(PLUGIN.format(body="raise ValueError"))
    assert main(["plugin", "test", str(folder)]) == 1
    report = shown(capsys)
    assert (report["passed"], report["checks"], report["error_category"]) == (False, checks[:3], "ValueError")
    (folder / "plugin.toml").write_text(MANIFEST.replace("10.0", "9.0"))
    assert main(["plugin", "validate", str(folder)]) == 1
    output = capsys.readouterr()
    assert output.err and not output.out
    made = tmp_path / "new" / "docs"
    assert main(["plugin", "docs", str(made)]) == 0
    assert capsys.readouterr().out == f"{made}/plugin-api-reference.md\n"
    assert (made / "plugin-api-reference.md").read_text(encoding="utf-8").startswith("# Yuki Plugin API 10.0\n\n由 ")
    monkeypatch.setitem(sys.modules, "yuki.plugin_host.manifest", None)
    for action in ("validate", "test"):
        assert main(["plugin", action, str(folder)]) == 1
        output = capsys.readouterr()
        assert not output.out and f"yuki plugin {action} 不可用：没有安装 Plugin API 10.0" in output.err


def test_runtime_diagnostics_name_what_is_missing(capsys):
    for command in ("snapshot", "memory-session"):
        assert main(["runtime", command]) == 1
        output = capsys.readouterr()
        assert not output.out and f"yuki runtime {command} 不可用：Host 没有" in output.err


def test_model_views(host, capsys):
    used = {"base_url": "http://model", "model": "m2", "reasoning_effort": "high"}
    profiles = {
        "main": {"model_env": "MODEL", "max_retries": 1, "reasoning_effort_env": "EFFORT"},
        "quiet": {"thinking_mode": "disabled"},
        "loud": {"thinking_mode": "enabled"},
        "either": {"thinking_mode": "configurable"},
        "direct": {"thinking_enabled": False},
    }
    host.reply(
        "GET",
        "models",
        {
            "valid": True,
            "document": {"profiles": profiles, "routes": {"chat_agent": "main", "memory_dream": "quiet"}},
            "task_requirements": {"chat_agent": ["tools"]},
            "profile_schema": {
                "properties": {
                    "id": {},
                    "base_url": {"default": ""},
                    "model": {},
                    "max_retries": {},
                    "thinking_enabled": {"default": True},
                    "reasoning_effort": {"default": "medium"},
                    "headers": {},
                }
            },
            "resolved_profiles": {name: used for name in profiles},
        },
    )
    chain = {"chain": ["main", "spare", "last"], "healthy": None, "state": "unknown", "durable": True}
    host.reply("GET", "models/fallbacks", {"model_fallback:chat_agent": chain})
    stats = {"invocations": 2, "total_tokens": 30, "sources": "extra"}
    host.reply("GET", "models/stats", {"summary": stats, "groups": [{"task": "chat_agent", "stats": stats}]})
    assert main(["model", "routes"]) == 0
    assert shown(capsys) == {
        "chat_agent": {
            "profile_id": "main",
            "fallback_profile_ids": ["spare", "last"],
            "required_capabilities": ["tools"],
        },
        "memory_dream": {"profile_id": "quiet", "fallback_profile_ids": [], "required_capabilities": []},
    }
    chain["chain"] = ["before", "spare"]
    host.reply("GET", "models/fallbacks", {"model_fallback:chat_agent": chain})
    assert main(["model", "routes"]) == 0
    assert shown(capsys)["chat_agent"]["fallback_profile_ids"] is None
    assert main(["model", "profiles"]) == 0
    rows = shown(capsys)
    assert rows["main"] == {
        "id": "main",
        "base_url": "http://model",
        "model": "m2",
        "max_retries": 1,
        "thinking_enabled": True,
        "reasoning_effort": "high",
        "headers": {},
    }
    assert [rows[name]["thinking_enabled"] for name in ("quiet", "loud", "either", "direct")] == [
        False,
        True,
        None,
        False,
    ]
    assert not any("thinking_mode" in row for row in rows.values())
    assert main(["model", "stats"]) == 0
    rows = shown(capsys)
    assert list(rows) == [
        "chat_agent",
        "memory_self_reflection",
        "memory_dream",
        "plugin_agent_session",
        "image_generation",
        "all",
    ]
    assert rows["all"]["invocations"] == rows["chat_agent"]["total_tokens"] / 15 == 2
    assert len(rows["memory_dream"]) == 12 and not any(rows["memory_dream"].values())


TESTS = str(Path(__file__).resolve().parent)
FAKE_CORE = """#!{python}
import json, os, sys
here = {here!r}
assert sys.argv[1:] == ["--arguments-stdin"], "an argument would show in the process list"
argv = json.load(sys.stdin)
sys.dont_write_bytecode = True
sys.path.insert(0, {tests!r})
import core_commands
if refused := core_commands.problem(argv):
    with open(here + "/refused.txt", "a") as log:
        log.write(refused + "\\n")
    sys.exit(refused)
with open(here + "/calls.jsonl", "a") as log:
    log.write(json.dumps({{"argv": argv, "token": os.environ.get("ONEBOT_ACCESS_TOKEN")}}) + "\\n")
for prefix, ok, value in json.load(open(here + "/answers.json")):
    if argv[2:2 + len(prefix)] == prefix:
        if ok:
            print(json.dumps(value, ensure_ascii=False))
            sys.exit(0)
        print(json.dumps({{"error": value}}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
sys.exit("unexpected " + repr(argv))
"""


class Core:
    """A `yuki-core` that records its arguments and answers the longest prepared prefix.

    It refuses what the real core's parser refuses, and the test that sent it fails."""

    def __init__(self, directory):
        self.directory, self.answers = directory, []
        self.data = directory / "data"
        self.data.mkdir()
        self.binary = directory / "yuki-core"
        self.binary.write_text(FAKE_CORE.format(python=sys.executable, here=str(directory), tests=TESTS))
        self.binary.chmod(0o755)
        (directory / "answers.json").write_text("[]")

    def reply(self, *prefix, value, ok=True):
        # A reply under a path the core does not have would never be asked for, or hide a stale command.
        node = core_commands.TREE
        for word in prefix:
            if "commands" not in node:
                break
            assert word in node["commands"], f"yuki-core has no command {prefix}"
            node = node["commands"][word]
        self.answers = [row for row in self.answers if row[0] != list(prefix)]
        self.answers.append([list(prefix), ok, value])
        self.answers.sort(key=lambda row: -len(row[0]))
        (self.directory / "answers.json").write_text(json.dumps(self.answers))

    def refuse(self, *prefix, reason):
        self.reply(*prefix, value="operator: " + json.dumps(reason), ok=False)

    def calls(self):
        """Every run since the last look, without `--data DIR`."""
        log = self.directory / "calls.jsonl"
        rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        log.unlink(missing_ok=True)
        assert all(row["argv"][:2] == ["--data", str(self.data)] for row in rows)
        return [row["argv"][2:] for row in rows]


@pytest.fixture
def core(tmp_path, monkeypatch):
    directory = tmp_path / "core"
    directory.mkdir()
    core = Core(directory)
    monkeypatch.setenv("YUKI_CORE_BIN", str(core.binary))
    monkeypatch.setenv("YUKI_CORE_DATA", str(core.data))
    yield core
    refused = directory / "refused.txt"
    assert not refused.exists(), refused.read_text()


SET = {"fact_ids": [3, 1], "source": "owner", "considered_through": 9, "revision": 2, "selected_at": None}
SHOWN_SET = {
    "fact_ids": [3, 1],
    "source": "owner",
    "revision": 2,
    "considered_through_fact_id": 9,
    "selected_at": None,
}


def test_resident_commands(core, capsys):
    resident = ["memory", "resident"]
    core.reply("operator", "memory", "resident", "show", value={"owner": "self", "explicit": [7], "core_set": SET})
    assert main([*resident, "show", "--self"]) == 0
    assert shown(capsys) == {"owner": "self:self", "explicit_fact_ids": [7], "core_set": SHOWN_SET}
    core.reply(
        "operator", "memory", "resident", "render", value={"text": "常驻记忆", "fact_ids": [3], "omitted_explicit": 1}
    )
    assert main([*resident, "render", "--conversation", "-c; rm"]) == 0
    assert capsys.readouterr().out == '常驻记忆\n{\n  "fact_ids": [\n    3\n  ],\n  "omitted_explicit": 1\n}\n'
    core.reply("operator", "memory", "resident", "set", value={"owner": "space:g", "core_set": SET})
    assert main([*resident, "set", "--space", "g", "--facts", "3, 1"]) == 0
    assert shown(capsys) == {"owner": "space:g", "core_set": SHOWN_SET}
    core.refuse("operator", "memory", "resident", "set", reason="at most 10 facts per owner")
    assert main([*resident, "set", "--self", "--facts", ""]) == 1
    assert shown(capsys) == {"owner": "self:self", "error": "at most 10 facts per owner"}
    core.reply("operator", "memory", "resident", "unlock", value={"owner": "space:g", "unlocked": True})
    assert main([*resident, "unlock", "--space", "g"]) == 0
    assert shown(capsys) == {"owner": "space:g", "unlocked": True}
    dream = {**SET, "source": "dream", "selected_at": "2026-12-01T00:00:00Z"}
    status = {
        "due_owners": ["space:g"],
        "pending": [],
        "oldest_pending_at": "2026-11-30T00:00:00Z",
        "sets": [{"owner": "self", "core_set": SET}, {"owner": "space:g", "core_set": dream}],
    }
    core.reply("operator", "memory", "resident", "status", value=status)
    assert main([*resident, "status"]) == 0
    seen = shown(capsys)
    assert (seen["due_owners"], seen["queue"], seen["last_selected_at"]) == (1, ["space:g"], dream["selected_at"])
    assert seen["sets"][0] == {"owner": "self:self", **SHOWN_SET}
    assert [call[3:] for call in core.calls()] == [
        ["show", "--self"],
        ["render", "--entry=-c; rm"],
        ["set", "--space=g", "--facts=3,1"],
        ["set", "--self", "--facts="],
        ["unlock", "--space=g"],
        ["status"],
    ]


def test_a_command_the_core_lacks_is_refused_by_the_stand_in():
    sound = (
        ["--data", "d", "operator", "memory", "resident", "set", "--self", "--facts="],
        ["--data", "d", "operator", "memory", "episodes", "set-title", "--", "5", "--text"],
        ["--data=d", "init", "--memory-mode", "lexical-only"],
    )
    for argv in sound:
        assert core_commands.problem(argv) is None
    for argv, reason in (
        (["operator", "resident", "status"], "yuki-core operator: no command 'resident'"),
        (["operator", "memory", "resident"], "yuki-core operator memory resident: a command is required"),
        (["operator", "memory", "resident", "status", "--all"], "yuki-core operator memory resident status: no option --all"),
        (["operator", "memory", "resident", "set", "--self"], "yuki-core operator memory resident set: missing --facts"),
        (["operator", "person", "get"], "yuki-core operator person get: missing id"),
        (["operator", "person", "get", "a", "b"], "yuki-core operator person get: unexpected 'b'"),
        (["init", "--memory-mode", "none"], "yuki-core init: --memory-mode does not take 'none'"),
        (["init", "--memory-mode"], "yuki-core init: --memory-mode needs a value"),
    ):
        assert core_commands.problem(argv) == reason


def conversations(*rows, through=8):
    return {"through": through, "conversations": list(rows)}


GROUP = {"id": "e", "kind": "space", "person": None, "space": "g"}
DIRECT = {"id": "p", "kind": "private", "person": PERSON, "space": None}


def test_renders_of_every_conversation_are_checked(core, capsys):
    resident, episodes = ("operator", "memory", "resident"), ("operator", "memory", "episodes")
    core.reply("operator", "memory", "conversations", value=conversations(GROUP, DIRECT))
    empty = {"text": "", "fact_ids": [], "omitted_explicit": 0}
    core.reply(*resident, "render", value=empty)
    core.reply(*resident, "render", "--entry=e", value={**empty, "fact_ids": [3, 1], "omitted_explicit": 2})
    assert main(["memory", "resident", "check"]) == 0
    group = {"conversation_id": "e", "kind": "space", "person_id": None, "space_id": "g"}
    assert shown(capsys) == {
        "conversations": 2,
        "with_resident_segment": 1,
        "unstable": [],
        "rendered": [{**group, "fact_ids": [3, 1], "omitted_explicit": 2}],
    }
    assert [call[-1] for call in core.calls()[1:]] == ["--entry=e"] * 2 + ["--entry=p"] * 2
    index = {"index_text": "x", "memorable": [5], "window": [6, 7], "through": 8}
    core.reply(*episodes, "render", value={**index, "memorable": [], "window": []})
    core.reply(*episodes, "render", "--entry=e", value=index)
    assert main(["memory", "episodes", "check"]) == 0
    assert shown(capsys) == {
        "conversations": 2,
        "through_fact_id": 8,
        "with_episodes": 1,
        "unstable": [],
        "rendered": [{**group, "index_fact_ids": [5, 6, 7]}],
    }


def test_a_render_that_changes_is_unstable(monkeypatch, capsys, tmp_path):
    from yuki import memory_cli

    renders = iter([[1], [2]])

    def operator(_settings, *arguments):
        if arguments[1] == "conversations":
            return conversations(GROUP)
        return {"text": "", "fact_ids": next(renders), "omitted_explicit": 0}

    monkeypatch.setattr(memory_cli, "operator", operator)
    assert main(["memory", "resident", "check"]) == 0
    assert shown(capsys)["unstable"] == ["e"]


def test_content_is_printed_only_when_asked_for(core, capsys):
    memory = ("operator", "memory")
    core.reply(*memory, "resident", "show", value={"owner": "space:g", "explicit": [7], "core_set": SET})
    core.reply(*memory, "content", "7,3,1", value={"facts": {"7": {"text": "甲", "title": None}}})
    show = ["memory", "resident", "show", "--space", "g"]
    assert main(show) == 0
    assert "content" not in shown(capsys)
    assert main([*show, "--content"]) == 0
    assert shown(capsys)["content"] == {"7": "甲"}
    row = {"fact_id": 5, "date": "2026-01-02", "since": "2026-01-03T00:00:00Z", "source": "owner"}
    held = {"owner": "space:g", "memorable": [row, {**row, "fact_id": 6}], "window": 4, "pending": 1}
    core.reply(*memory, "episodes", "show", value={**held, "through": 8, "locked": True, "revision": 3})
    core.reply(*memory, "content", "5,6", value={"facts": {"5": {"text": "正文", "title": "題"}}})
    assert main(["memory", "episodes", "show", "--conversation", "e", "--content"]) == 0
    assert shown(capsys)["memorable"] == [{**row, "title": "題"}, {**row, "fact_id": 6}]


def test_episode_commands(core, capsys, tmp_path):
    episodes = ["memory", "episodes"]
    row = {"fact_id": 5, "date": "2026-01-02", "since": "2026-01-03T00:00:00Z", "source": "owner"}
    held = {
        "owner": "space:g",
        "memorable": [row],
        "window": 4,
        "pending": 1,
        "months": {},
        "through": 8,
        "locked": True,
        "revision": 3,
        "as_of": None,
    }
    core.reply("operator", "memory", "episodes", "show", value=held)
    core.reply("operator", "memory", "episodes", "show", "--entry=new", value={"owner": "space:n", "row": None})
    assert main([*episodes, "show", "--conversation", "e"]) == 0
    assert shown(capsys) == {
        "owner": "space:g",
        "exists": True,
        "locked": True,
        "revision": 3,
        "through_fact_id": 8,
        "recent": 4,
        "pending": 1,
        "memorable": [row],
    }
    assert main([*episodes, "show", "--conversation", "new"]) == 0
    assert shown(capsys)["exists"] is False
    core.refuse("operator", "memory", "episodes", "set", reason="unavailable_fact: [1, 2]")
    assert main([*episodes, "set", "--conversation", "e", "--facts", "1,2"]) == 1
    assert shown(capsys) == {"error": "unavailable_fact", "fact_ids": [1, 2]}
    core.refuse("operator", "memory", "episodes", "lock", reason=f"no_index_row: space:{SECRET}")
    assert main([*episodes, "lock", "--conversation", "e"]) == 1
    assert shown(capsys) == {"error": "no_index_row", "owner": "space:g"}
    core.reply("operator", "memory", "episodes", "set-title", value={"fact_id": 5, "title": "--新題"})
    core.calls()
    assert main([*episodes, "set-title", "--fact", "5", "--text=--新題"]) == 0
    assert core.calls() == [["operator", "memory", "episodes", "set-title", "--", "5", "--新題"]]
    capsys.readouterr()

    chosen = {"generated": list(range(4000)), "memorable": [5]}
    plan = {"owner": "space:g:1", "base_revision": 3, "through": 8, "recent": [6, 7], **chosen}
    held = {**plan, "base_locked": False, "pool": [5]}
    core.reply("operator", "memory", "episodes", "generate", value={"plans": [held] * 8})
    out = tmp_path / "plan.json"
    assert main([*episodes, "generate", "--all", "--out", str(out)]) == 0
    assert shown(capsys) == {"output": str(out), "planned": 8, "model_calls": 0, "rejected": []}
    # The file is upstream's own: `yuki memory episodes` of either one reads what the other wrote.
    written = json.loads(out.read_text())
    assert written["generated_at"]
    owner = {"owner_kind": "space", "owner_id": "g:1", "base_revision": 3}
    index = {**owner, "through_fact_id": 8, "recent_fact_ids": [6, 7], **chosen, "reasons": []}
    assert written["indexes"] == [index] * 8
    core.calls()
    refused = {"owner": "space:g:1", "code": "revision_changed", "fact_ids": []}
    core.reply("operator", "memory", "episodes", "apply", value={"applied": [], "rejected": [refused]})
    assert main([*episodes, "apply", str(out)]) == 1
    calls = core.calls()
    assert len(calls) > 1 and all(len(call[-1].encode()) < 128 * 1024 for call in calls)
    assert [p for call in calls for p in json.loads(call[-1])["plans"]] == [plan] * 8
    assert shown(capsys) == {"applied": [], "rejected": [refused] * len(calls)}
    index = {**index, "owner_kind": "private", "owner_id": PERSON, "reasons": ["更重要"]}
    out.write_text(json.dumps({"generated_at": "2026-01-01T00:00:00+00:00", "indexes": [index]}))
    assert main([*episodes, "apply", str(out)]) == 1
    assert json.loads(core.calls()[0][-1])["plans"] == [{**plan, "owner": f"private:{PERSON}"}]
    capsys.readouterr()
    for foreign in ({"plans": [plan]}, {"indexes": [{"owner_kind": "space"}]}, []):
        out.write_text(json.dumps(foreign))
        assert main([*episodes, "apply", str(out)]) == 1
        assert "计划文件" in capsys.readouterr().err
    assert not core.calls()


ENTRY = {"section": "identity", "text": "私密的一行", "fact_ids": [4], "predecessors": [2]}


def head(**more):
    return {
        "person_id": PERSON,
        "audience": "public",
        "merged_into": None,
        "version": 2,
        "locked": False,
        "signature": "s1",
        "attempted_at": None,
        "available": {"facts": 1, "signature": "s2"},
        "entries": [ENTRY],
        "topics": [{"text": "話題", "fact_ids": [4], "predecessors": [2]}],
        **more,
    }


def test_profile_reads_hide_text_and_follow_the_root(core, capsys):
    read = ("operator", "control", "read")
    core.reply(*read, "memory.profile.show", value=head())
    old = {"person_id": "old", "audience": "public", "content": False}
    core.reply(*read, "memory.profile.show", json.dumps(old), value=head(merged_into=PERSON))
    version = {
        "version": 2,
        "source": "owner",
        "run": None,
        "created_at": "2026-01-01T00:00:00Z",
        "entries": 1,
        "topics": 1,
        "reason": "原因",
    }
    core.reply(*read, "memory.profile.history", value={"versions": [version]})
    target = ["--person", "old", "--audience", "public"]
    assert main(["memory", "profile", "show", *target]) == 0
    text = capsys.readouterr().out
    assert "私密的一行" not in text
    seen = json.loads(text)
    assert (seen["person_id"], seen["reason"], seen["available_signature"]) == (PERSON, "原因", "s2")
    assert seen["entries"] == [{"section": "identity", "fact_ids": [4]}]
    assert seen["topics"] == [{"text": "話題", "fact_ids": [4]}]
    assert main(["memory", "profile", "show", *target, "--content"]) == 0
    assert shown(capsys)["entries"][0]["text"] == "私密的一行"
    assert main(["memory", "profile", "history", *target]) == 0
    assert shown(capsys)["versions"][0]["dream_run_public_id"] is None
    diff = {"from": 1, "to": 2, "added": [ENTRY], "removed": [], "rewritten": [[ENTRY, ENTRY]]}
    core.reply(*read, "memory.profile.diff", value={**diff, "unchanged": 0, "reordered": False, "topics": {}})
    core.calls()
    assert main(["memory", "profile", "diff", *target, "--from", "1", "--to", "2"]) == 0
    assert "私密的一行" not in capsys.readouterr().out
    assert json.loads(core.calls()[-1][-1]) == {"person_id": PERSON, "audience": "public", "from": 1, "to": 2}
    core.refuse(*read, "memory.profile.diff", reason="unknown_version: 9")
    assert main(["memory", "profile", "diff", *target, "--from", "1", "--to", "9"]) == 1
    assert shown(capsys) == {"error": "unknown_version"}


def test_profile_writes(core, capsys, tmp_path):
    read, write = ("operator", "control", "read"), ("operator", "control", "write")
    core.reply(*read, "memory.profile.show", value=head())
    done = {"person_id": PERSON, "audience": "public", "version": 3, "written": True, "locked": True}
    core.reply(*write, "memory.profile.apply", value=done)
    core.reply(*write, "memory.profile.rollback", value={**done, "dropped": [4]})
    entry, topic = {k: ENTRY[k] for k in ("section", "text", "fact_ids")}, {"text": "話題", "fact_ids": [4]}
    planned = {
        "person_id": PERSON,
        "audience": "public",
        "base_version": 2,
        "signature": "s2",
        "complete": True,
        "reason": "離線",
        "generated": [entry],
        "entries": [entry],
        "generated_topics": [topic],
        "topics": [topic],
    }
    plans = [
        planned,
        {**planned, "topics": []},
        {**planned, "entries": [{**entry, "text": f"  {entry['text']}\n"}], "complete": False},
        {**planned, "base_version": 1},
        {**planned, "signature": "gone"},
    ]
    path = tmp_path / "plan.json"
    path.write_text(json.dumps({"generated_at": "2026-01-01T00:00:00+00:00", "profiles": plans}))
    assert main(["memory", "profile", "apply", str(path)]) == 1
    result = shown(capsys)
    # The lock shown is the Host's own, and one write carries everything that is stored.
    assert [(row["edited"], row["locked"]) for row in result["applied"]] == [
        (False, True),
        (True, True),
        (False, True),
    ]
    assert [row["code"] for row in result["rejected"]] == ["version_changed", "signature_changed"]
    calls = [call for call in core.calls() if call[2] == "write"]
    assert [call[3] for call in calls] == ["memory.profile.apply"] * 3
    writes = [json.loads(call[-1]) for call in calls]
    assert [body["reason"] for body in writes] == [
        "owner apply: 離線",
        "owner apply (edited): 離線",
        "owner apply: 離線",
    ]
    assert [(body["keep_lock"], body["incomplete"]) for body in writes] == [
        (True, False),
        (False, False),
        (True, True),
    ]
    assert all(body["expected_version"] == 2 and body["signature"] == "s2" for body in writes)
    assert all(body["entries"] == [entry] for body in writes)

    target = ["--person", PERSON, "--audience", "public"]
    assert main(["memory", "profile", "rollback", *target, "--to", "1"]) == 0
    seen = shown(capsys)
    assert (seen["rolled_back_to"], seen["current_version"], seen["dropped_fact_ids"]) == (1, 3, [4])
    core.refuse(*write, "memory.profile.lock", reason="version_conflict")
    assert main(["memory", "profile", "lock", *target]) == 1
    assert shown(capsys) == {"error": "version_changed"}

    core.reply(*write, "memory.profile.pin", value={})
    members = {"space": "g", "members": [PERSON], "source": "owner", "run": None, "updated_at": "t"}
    core.reply(*read, "memory.profile.members", value=members)
    core.calls()
    assert main(["memory", "profile", "members", "--space", "g", "--pin", f"{PERSON}, b"]) == 0
    assert json.loads(core.calls()[0][-1])["persons"] == [PERSON, "b"]
    assert shown(capsys)["members"]["person_ids"] == [PERSON]


def test_only_the_hosts_own_database_is_accepted(core, capsys, tmp_path):
    core.reply("operator", "memory", "resident", "status", value={"due_owners": [], "oldest_pending_at": None, "sets": []})
    status = ["memory", "resident", "status", "--database-url"]
    alias = tmp_path / "alias"
    alias.symlink_to(core.data)
    for path in (core.data / "core.sqlite", alias / "core.sqlite"):
        for scheme in ("sqlite", "sqlite+aiosqlite"):
            assert main([*status, f"{scheme}:///{path}"]) == 0
    assert len(core.calls()) == 4
    capsys.readouterr()
    for url in (
        "sqlite+aiosqlite:///./data/yuki.db",
        f"postgresql://user:{SECRET}@db/yuki",
        f"sqlite:///{core.data}/core.sqlite?mode=ro",
        "",
    ):
        assert main([*status, url]) == 1
        output = capsys.readouterr()
        assert "只能有一个写入者" in output.err and SECRET not in output.err and not output.out
    assert not core.calls()


@pytest.mark.parametrize(
    "command",
    [
        "audit --database-url x",
        "stats --database-url x",
        "hygiene scan --database-url x",
        "hygiene apply f --database-url x",
        "hygiene rebuild-fts f --database-url x",
        "hygiene task-scoped show --plan p",
        "hygiene task-scoped apply --plan p",
        "hygiene task-scoped revert --plan p",
        "resident select --space g --dry-run",
        "episodes status",
        "episodes backfill-titles --limit 1",
        "profile generate --displayed --out o",
        "profile check",
        "profile status",
    ],
)
def test_memory_commands_the_host_lacks_say_so(core, capsys, command):
    assert main(["memory", *command.split()]) == 1
    output = capsys.readouterr()
    assert "不可用：Host 没有" in output.err and not output.out
    assert not core.calls()


def test_statistics_refuse_a_window_upstream_refuses(core, capsys):
    for hours in ("0", "2161", "nan"):
        assert main(["memory", "stats", "--database-url", "x", "--hours", hours]) == 1
        assert "(0, 2160]" in capsys.readouterr().err


def test_a_stopped_host_is_an_error(core, capsys):
    core.reply("operator", "memory", "resident", "status", value=f"Connection refused (os error {errno.ECONNREFUSED})", ok=False)
    assert main(["memory", "resident", "status"]) == 1
    output = capsys.readouterr()
    assert "Connection refused" in output.err and not output.out


def person(**more):
    view = {"original": PERSON, "root": PERSON, "family": [PERSON, "older"], "enabled": True}
    return {**view, "root_enabled": True, **more}


STORE = ("operator", "privacy", "store-secret")


def test_secret_set_leaves_the_check_and_the_write_to_the_host(core, capfd, monkeypatch, tmp_path):
    monkeypatch.setenv("SOURCE", SECRET)
    core.reply(*STORE, value={"stored": True})
    assert main(["secret", "set", PERSON, "TOKEN", "--from-env", "SOURCE"]) == 0
    # One operation: nothing is looked up first and written later. The value is on standard input only.
    assert core.calls() == [[*STORE, "--", PERSON, "TOKEN", SECRET]]
    output = capfd.readouterr()
    assert output.out == "密钥已保存。\n" and not output.err
    assert not list(tmp_path.rglob("command.secrets.json"))


def test_files_root_makes_belong_to_the_folders_owner(tmp_path, monkeypatch):
    from yuki.sandbox import command_secrets

    given = []
    monkeypatch.setattr(command_secrets.os, "geteuid", lambda: 0)
    monkeypatch.setattr(command_secrets.os, "fchown", lambda fd, *owner: given.append(owner))
    file = (tmp_path / "file").open("wb")
    own = tmp_path.stat()

    class Folder:
        def stat(self):
            return type("Status", (), {"st_uid": own.st_uid + 1, "st_gid": 10001})

    with file:
        command_secrets._hand_over(file.fileno(), tmp_path)
        assert not given
        command_secrets._hand_over(file.fileno(), Folder())
    assert given == [(own.st_uid + 1, 10001)]


def test_secret_set_refusals(core, capfd, monkeypatch):
    monkeypatch.setenv("SOURCE", SECRET)
    argv = ["secret", "set", PERSON, "TOKEN", "--from-env"]
    for code, message in (
        ("invalid_name", "名称用大写"),
        ("short_secret", "密钥太短"),
        ("invalid_value", "单行"),
        ("secret_owner_required", "需要当前可用的本人身份"),
        ("secret_file_full", "容量不足"),
        ("secret_unavailable", "无法访问私有密钥文件"),
    ):
        core.refuse(*STORE, reason=code)
        with pytest.raises(SystemExit, match=message):
            main([*argv, "SOURCE"])
    core.refuse(*STORE, reason=f"secret_unavailable: {SECRET}")
    with pytest.raises(SystemExit, match="无法访问私有密钥文件"):
        main([*argv, "SOURCE"])
    core.refuse(*STORE, reason="command_secrets_unavailable")
    assert main([*argv, "SOURCE"]) == 1
    with pytest.raises(SystemExit, match="指定的环境变量不存在"):
        main([*argv, "ABSENT"])
    output = capfd.readouterr()
    assert "command_secrets_unavailable" in output.err and not output.out and SECRET not in output.err


async def test_command_secrets_use_and_forget(tmp_path):
    from yuki.sandbox.command_secrets import CommandSecrets, SecretError

    async def identity(_person):
        return person()

    async def own(source):
        return source.get("origin") == "user_message"

    store = CommandSecrets(identity, tmp_path / "model_profiles.toml", own)
    await store.store(PERSON, "TOKEN", SECRET)
    assert store.path.stat().st_mode & 0o777 == 0o600
    assert store.contains_value(f"x{SECRET}y") and not store.contains_value("x")
    assert await store.names(PERSON) == {"TOKEN": "未使用"}
    source = {"actor_person_id": PERSON, "origin": "user_message"}
    assert await store.for_command(source, ["TOKEN"]) == {"TOKEN": SECRET}
    assert await store.names(PERSON) != {"TOKEN": "未使用"}
    unchecked = CommandSecrets(identity, tmp_path / "model_profiles.toml")
    for holder, asked, names, code in (
        (store, {**source, "plugin_id": "p"}, ["TOKEN"], "secret_owner_required"),
        (store, {**source, "origin": "other"}, ["TOKEN"], "secret_owner_required"),
        (unchecked, source, ["TOKEN"], "secret_owner_required"),
        (store, source, ["OTHER"], "secret_missing"),
    ):
        with pytest.raises(SecretError) as refused:
            await holder.for_command(asked, names)
        assert refused.value.code == code and SECRET not in str(refused.value)
    assert await store.remove(PERSON, "TOKEN") and not await store.remove(PERSON, "TOKEN")
    await store.store(PERSON, "TOKEN", SECRET)
    await store.forget((PERSON, "older"))
    assert json.loads(store.path.read_text()) == {}


def test_both_yuki_packages_load_from_separate_places():
    import yuki
    import yuki.sandbox.command_secrets as secrets
    import yuki.secret_cli as client

    assert yuki.__version__ == "4.2.1"
    assert secrets.__file__.rsplit("/", 2)[0] != client.__file__.rsplit("/", 1)[0]


def test_gateway_doctor_needs_no_host(capsys):
    assert main(["gateway", "doctor", "--provider", "snowluma"]) == 0
    payload = shown(capsys)
    assert payload["reverse_ws_paths"] == ["/onebot/v11/snowluma/ws"]
    assert len(payload["core_actions"]) == 7 and payload["live_probe"] == "not_run"
    assert payload["core_actions"][0] == {
        "action": "send_private_msg",
        "effect": "send",
        "provider_capability": "send_private",
        "required_parameters": ["user_id", "message"],
    }


def test_init_db(core, capsys):
    read = ("operator", "control", "read", "character.get")
    character = {"id": "c", "display_name": "Yuki", "revision": 1, "avatar_revision": 0}
    core.reply(*read, value="No such file or directory (os error 2)", ok=False)
    core.reply("init", value={"status": "initialized", "schema_version": 1})
    core.reply("migrate", value={"status": "migrated", "schema_version": 1})
    core.reply(
        "migrate", "--character-name=Yuki", value={"status": "migrated", "character": {**character, "kind": "x"}}
    )
    assert main(["init-db"]) == 0
    assert not capsys.readouterr().out
    # One object, the character, whether the directory is new, stopped or in use.
    assert main(["init-db", "--character-name", "Yuki"]) == 0
    assert shown(capsys) == character
    (core.data / "yuki.toml").write_text("format_version = 1\n")
    assert main(["init-db", "--character-name", "Yuki"]) == 0
    assert shown(capsys) == character
    first, init, migrate, _, again, named, *stopped = core.calls()
    assert (first[0], migrate) == ("operator", ["migrate"])
    # A `hybrid` configuration without an embedding model is one the core cannot load again.
    assert init == again == ["init", "--memory-mode", "lexical-only"]
    assert named == ["migrate", "--character-name=Yuki"]
    assert [call[0] for call in stopped] == ["operator", "migrate"]

    core.reply(*read, value=character)
    assert main(["init-db"]) == 0
    assert not capsys.readouterr().out
    # The character of a running Host keeps its name, one that was never changed too.
    assert main(["init-db", "--character-name", "新名"]) == 0
    assert shown(capsys) == character
    assert [call[2] for call in core.calls()] == ["read", "read"]


def test_setup_reaches_yuki_setup_unchanged(core, monkeypatch, capsys):
    from yuki import deployment_cli

    runs = []
    monkeypatch.setattr(deployment_cli.os, "execvp", lambda *call: runs.append(call))
    for argv in (
        [],
        ["validate", "--deployment-root", "/a b", "--unknown=1"],
        ["--url", "snowluma", "environment-check", "--network"],
        ["--help"],
    ):
        assert main(["setup", *argv]) == 0
        assert runs.pop() == ("yuki-setup", ["yuki-setup", *argv])
    assert not core.calls()

    core.reply("setup", value={})
    assert main(["setup", "--deployment-root", "/deploy", "snowluma", "--image", "repo/x:1"]) == 0
    assert main(["setup", "snowluma", "--disable", "--deployment-root", "/deploy"]) == 0
    assert "已在 .env 停用附带 SnowLuma" in capsys.readouterr().out
    assert core.calls() == [
        ["setup", "snowluma", "--deployment-root=/deploy", "--image=repo/x:1"],
        ["setup", "snowluma", "--deployment-root=/deploy", "--disable"],
    ]
    assert not runs


def test_snowluma_config_takes_the_token_out_of_sight(core, tmp_path, capfd):
    (tmp_path / ".env").write_text(f"onebot_access_token={SECRET}\n")
    core.reply("render-snowluma-config", value={})
    assert main(["render-snowluma-config", "--output", "onebot.json"]) == 0
    row = json.loads((core.directory / "calls.jsonl").read_text())
    assert row["token"] == SECRET and SECRET not in " ".join(row["argv"])
    output = capfd.readouterr()
    assert SECRET not in output.out + output.err
    core.reply("render-snowluma-runtime", value={})
    core.calls()
    assert main(["render-snowluma-runtime", "--output", "x"]) == 0
    assert core.calls() == [["render-snowluma-runtime", "--output=x"]]


def test_the_pairing_link_install_sh_prints(monkeypatch):
    from yuki.config import Settings
    from yuki.services.client_link import pairing_link

    assert Settings().client_public_url == ""
    monkeypatch.setenv("CLIENT_PUBLIC_URL", " https://yuki.example/ ")
    link = pairing_link(Settings().client_public_url, "a b")
    assert link == "yuki://pair?server=https%3A%2F%2Fyuki.example&code=a+b"
    for bad in ("yuki.example", "ftp://yuki.example", "https://u:p@yuki.example", "https://yuki.example?x=1"):
        monkeypatch.setenv("CLIENT_PUBLIC_URL", bad)
        with pytest.raises(ValueError, match="CLIENT_PUBLIC_URL"):
            _ = Settings().client_public_url


LEGACY_CORE = """#!{python}
import hashlib, json, pathlib, sqlite3, stat, sys, time
assert sys.argv[1:] == ["--arguments-stdin"]
argv = json.load(sys.stdin)
sys.dont_write_bytecode = True
sys.path.insert(0, {tests!r})
import core_commands
if refused := core_commands.problem(argv):
    print(json.dumps({{"error": refused}}), file=sys.stderr)
    sys.exit(2)
def refuse(code):
    print(json.dumps({{"error": code}}), file=sys.stderr)
    sys.exit(1)
def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()
def revision(folder):
    keys = folder / "model_profiles.secrets.json"
    content = (folder / "model_profiles.toml").read_bytes() + (keys.read_bytes() if keys.exists() else b"")
    return int(hashlib.sha256(content).hexdigest()[:12], 16)
here, data = pathlib.Path({here!r}), pathlib.Path(argv[1])
assert argv[0] == "--data" and argv[2] == "import-models" and "--stopped-copy" in argv
options = dict(item.split("=", 1) for item in argv[3:] if "=" in item)
capture, profile = pathlib.Path(options["--environment"]), pathlib.Path(options["--profile"])
with open(here / "legacy.jsonl", "a") as log:
    log.write(json.dumps({{
        "argv": argv,
        "mode": stat.S_IMODE(capture.stat().st_mode),
        "folder": stat.S_IMODE(capture.parent.stat().st_mode),
        "marked": (capture.parent / "operation.json").is_file(),
        "names": sorted(json.loads(capture.read_text())),
    }}) + "\\n")
found = revision(profile.parent)
files = {{"profile": digest(profile), "environment": digest(capture)}}
keys = profile.with_name("model_profiles.secrets.json")
if keys.exists():
    files["sidecar"] = digest(keys)
if "--dotenv" in options:
    files["dotenv"] = digest(pathlib.Path(options["--dotenv"]))
if "--inspect" not in argv and options.get("--revision") != str(found):
    refuse("source_revision_changed")
with sqlite3.connect(options["--database"]) as used:
    if used.execute("SELECT version_num FROM alembic_version").fetchall() != [("0187",)]:
        refuse("unsupported_legacy_schema")
    rows = used.execute(
        "SELECT id,version,config_key,scope_type,value_json,apply_mode,canonical_person_id,canonical_space_id"
        " FROM runtime_config_overrides ORDER BY id"
    ).fetchall()
    report = {{
        "ok": True, "source_revision": found, "source_profile": str(profile),
        "source_database": options["--database"], "source_files": files,
    }}
    if "--inspect" in argv:
        print(json.dumps({{**report, "status": "inspected", "revision": found}}))
        sys.exit()
    used.execute("DELETE FROM runtime_config_overrides")
if data.exists():
    refuse("destination_exists_use_original_resume")
data.mkdir(0o700)
if (here / "stop").exists():
    (here / "stop").unlink()
    (here / "stopped").touch()
    deadline = time.monotonic() + 30
    while not (here / "go").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
(data / "import-intent.json").write_text("{{}}")
if (here / "fail").exists():
    (here / "fail").unlink()
    print(json.dumps({{**report, "ok": False, "partial": True, "error_category": "legacy_changed"}}))
    sys.exit(1)
(data / "model_profiles.toml").write_text(profile.read_text() + "imported = " + rows[0][4] + "\\n")
(data / "model_profiles.secrets.json").write_text(keys.read_text() if keys.exists() else "{{}}")
if (here / "edit").exists():
    profile.write_text(profile.read_text() + "# edited\\n")
    report["source_files"]["profile"] = digest(profile)
result = {{
    **report, "partial": False, "status": "reconciled", "error_category": None, "revision": revision(data),
    "apply_mode": "restart", "output": str(data), "migrated": ["asr"], "consumed_env_fields": ["LLM_TEMPERATURE"],
    "files": {{name: digest(data / name) for name in ("model_profiles.toml", "model_profiles.secrets.json")}},
}}
(data / "reconciliation.json").write_text(json.dumps(result))
if (here / "lose").exists():
    (data / "model_profiles.secrets.json").unlink()
print(json.dumps(result))
"""
LEGACY_SCHEMA = """
CREATE TABLE alembic_version(version_num VARCHAR(32) NOT NULL PRIMARY KEY);
INSERT INTO alembic_version VALUES('0187');
CREATE TABLE runtime_config_overrides(id INTEGER PRIMARY KEY, version INTEGER NOT NULL, config_key TEXT NOT NULL,
    scope_type TEXT NOT NULL, value_json TEXT NOT NULL, apply_mode TEXT NOT NULL, canonical_person_id TEXT,
    canonical_space_id TEXT);
INSERT INTO runtime_config_overrides VALUES(1, 1, 'llm.max_output_tokens', 'global', '771', 'hot', NULL, NULL);
"""
LEGACY_MODELS = """schema_version = 3
[profiles.main]
provider = "openai_compatible"
protocol = "chat_completions"
base_url = "http://127.0.0.1:9/v1"
api_key_env = "MY_PROVIDER_KEY"
model = "main"
timeout_seconds = 600.0
max_retries = 2
default_temperature = 0.7
default_max_output_tokens = 32768
capabilities = ["tools"]
[routes]
chat_agent = "main"
"""
MIGRATE = ["admin", "model", "migrate-legacy"]


@pytest.fixture
def legacy(tmp_path, monkeypatch):
    """A stopped old installation, and a stand-in importer that retires a row of the database it is given."""
    binary = tmp_path / "legacy-core"
    binary.write_text(LEGACY_CORE.format(python=sys.executable, here=str(tmp_path), tests=TESTS))
    binary.chmod(0o755)
    folder, database = tmp_path / "webui-config", tmp_path / "old.db"
    folder.mkdir()
    (folder / "model_profiles.toml").write_text(LEGACY_MODELS)
    with closing(sqlite3.connect(database)) as db:
        db.executescript(LEGACY_SCHEMA)
    monkeypatch.setenv("YUKI_CORE_BIN", str(binary))
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database}")
    monkeypatch.setenv("YUKI_CONTROL_CREDENTIAL", CREDENTIAL)
    for name in ("LLM_API_KEY", "MY_PROVIDER_KEY", "UNRELATED_SECRET"):
        monkeypatch.setenv(name, SECRET)
    before = database.read_bytes()
    yield folder
    assert database.read_bytes() == before, "the original database is never written"


def legacy_runs(folder):
    return [json.loads(line) for line in (folder.parent / "legacy.jsonl").read_text().splitlines()]


def left(folder):
    return sorted(path.name for path in folder.iterdir())


def in_use(folder):
    """What the next start of the Host reads."""
    return {path.name: path.read_bytes() for path in (folder / "yuki-core").iterdir()}


def reported(capfd):
    return json.loads(capfd.readouterr().out)


def test_migrate_legacy_starts_again_after_a_failure_and_leaves_no_captured_environment(legacy, capfd):
    (legacy.parent / "fail").touch()
    assert main(MIGRATE) == 1
    assert json.loads(capfd.readouterr().out)["partial"] is True
    # Neither the keys nor half a result stay behind: the next run needs only the originals.
    assert left(legacy) == ["model_profiles.toml"]
    assert main(MIGRATE) == 0
    output = capfd.readouterr()
    destination = legacy / "yuki-core-models"
    first = json.loads(output.out)
    assert (first["ok"], first["status"], first["destination"]) == (True, "reconciled", str(destination))
    assert left(legacy) == ["model_profiles.toml", "yuki-core", "yuki-core-models"]
    runs = legacy_runs(legacy)
    asked = f"--revision={first['source_revision']}"
    assert [[item for item in run["argv"] if item in ("--inspect", asked)] for run in runs] == [
        ["--inspect"],
        [asked],
    ] * 2
    for run in runs:
        assert (run["mode"], run["folder"], run["marked"]) == (0o600, 0o700, True)
        assert {"LLM_API_KEY", "MY_PROVIDER_KEY"} <= set(run["names"])
        assert not {"YUKI_CONTROL_CREDENTIAL", "UNRELATED_SECRET"} & set(run["names"])
        assert SECRET not in " ".join(run["argv"])
        assert f"--database={legacy.parent / 'old.db'}" not in run["argv"]
    assert SECRET not in output.out + output.err
    assert main(MIGRATE) == 0
    assert json.loads(capfd.readouterr().out)["replayed"] is True
    (destination / "reconciliation.json").unlink()
    assert main(MIGRATE) == 1
    assert json.loads(capfd.readouterr().out)["error_category"] == "destination_exists"


def test_migrate_legacy_continues_after_it_was_killed(legacy, capfd):
    # Killed after the destination was made and before anything was in it, which the program cannot resume.
    (legacy.parent / "stop").touch()
    code = "import sys; from yuki.__main__ import main; sys.exit(main(sys.argv[1:]))"
    process = subprocess.Popen(
        [sys.executable, "-c", code, *MIGRATE],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))},
        stdout=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 20
        while not (legacy.parent / "stopped").exists():
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
        # A second one meanwhile changes nothing of the first.
        assert main(MIGRATE) == 1
        assert json.loads(capfd.readouterr().out)["error_category"] == "import_active"
        assert (legacy / ".yuki-core-models.import" / "environment.json").is_file()
    finally:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
    assert ".yuki-core-models.import" in left(legacy)
    assert main(MIGRATE) == 0
    assert left(legacy) == ["model_profiles.toml", "yuki-core", "yuki-core-models"]


def test_migrate_legacy_gives_the_next_start_what_it_imported(legacy, capfd):
    original = (legacy / "model_profiles.toml").read_bytes()
    assert main(MIGRATE) == 0
    first, imported = reported(capfd), legacy / "yuki-core-models"
    written = in_use(legacy)
    assert written == {
        name: (imported / name).read_bytes() for name in ("model_profiles.toml", "model_profiles.secrets.json")
    }
    assert b"imported = 771" in written["model_profiles.toml"]
    assert first["in_use"] == str(legacy / "yuki-core/model_profiles.toml")
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in (legacy / "yuki-core").iterdir())
    # The previous image reads the file it always read.
    assert (legacy / "model_profiles.toml").read_bytes() == original

    # Stopped before both files were there: the next run finishes it, and needs no second import.
    source = json.loads((imported / "source.json").read_text())
    assert source.pop("in_use") is True
    (imported / "source.json").write_text(json.dumps(source))
    (legacy / "yuki-core/model_profiles.toml").unlink()
    assert main(MIGRATE) == 0
    assert reported(capfd)["replayed"] is True and in_use(legacy) == written

    # Upstream: a repeat with the new revision does not undo what was changed since.
    (legacy / "yuki-core/model_profiles.toml").write_text("later = 1\n")
    assert main([*MIGRATE, "--revision", str(first["revision"])]) == 0
    assert reported(capfd)["replayed"] is True
    assert in_use(legacy)["model_profiles.toml"] == b"later = 1\n"
    assert len(legacy_runs(legacy)) == 2


@pytest.mark.parametrize("name", ["model_profiles.toml", "model_profiles.secrets.json", ".python-upgrade-models.json"])
def test_migrate_legacy_replaces_no_model_file_of_the_host(legacy, capfd, name):
    (legacy / "yuki-core").mkdir()
    (legacy / "yuki-core" / name).write_text("theirs")
    assert main(MIGRATE) == 1
    assert reported(capfd)["error_category"] == "host_models_exist"
    assert in_use(legacy) == {name: b"theirs"} and left(legacy) == ["model_profiles.toml", "yuki-core"]


def test_migrate_legacy_repeats_only_the_import_it_made(legacy, monkeypatch, capfd):
    assert main([*MIGRATE, "--revision", "1"]) == 1
    assert reported(capfd)["error_category"] == "source_revision_changed"
    assert left(legacy) == ["model_profiles.toml"]
    assert main(MIGRATE) == 0
    first, runs = reported(capfd), len(legacy_runs(legacy))
    assert main([*MIGRATE, "--revision", "1"]) == 1
    assert reported(capfd)["error_category"] == "source_revision_changed"
    # The settings an import took over are to be removed from the environment. That is no other source.
    monkeypatch.setenv("LLM_MODEL", "other")
    assert main([*MIGRATE, "--revision", str(first["source_revision"])]) == 0
    assert reported(capfd)["replayed"] is True

    keys = legacy / "model_profiles.secrets.json"
    keys.write_text('{"version":1,"keys":{}}')
    assert main(MIGRATE) == 1
    assert reported(capfd)["error_category"] == "import_source_changed"
    keys.unlink()
    other = legacy.parent / "other.db"
    with closing(sqlite3.connect(other)) as db:
        db.executescript(LEGACY_SCHEMA.replace("771", "772"))
    with monkeypatch.context() as patched:
        patched.setenv("DATABASE_URL", f"sqlite:///{other}")
        assert main(MIGRATE) == 1
    assert reported(capfd)["error_category"] == "import_source_changed"

    # A file that is gone or not as it was written is no complete import.
    written = legacy / "yuki-core-models/model_profiles.secrets.json"
    content = written.read_bytes()
    for change in (written.unlink, lambda: written.write_bytes(b"{ }")):
        change()
        assert main(MIGRATE) == 1
        assert reported(capfd)["error_category"] == "destination_exists"
    written.write_bytes(content)
    assert main(MIGRATE) == 0
    assert reported(capfd)["replayed"] is True and len(legacy_runs(legacy)) == runs


@pytest.mark.parametrize(
    ("happens", "category"), [("lose", "destination_unconfirmed"), ("edit", "import_source_changed")]
)
def test_migrate_legacy_uses_no_import_that_is_not_what_it_says(legacy, capfd, happens, category):
    (legacy.parent / happens).touch()
    assert main(MIGRATE) == 1
    assert reported(capfd)["error_category"] == category
    assert left(legacy) == ["model_profiles.toml"]


def test_migrate_legacy_holds_the_lock_of_the_database_itself(legacy, monkeypatch, capfd):
    link = legacy.parent / "link.db"
    link.symlink_to(legacy.parent / "old.db")
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{link}")
    with open(legacy.parent / "old.db.application.lock", "ab") as running:
        fcntl.flock(running, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert main(MIGRATE) == 1
    assert reported(capfd)["error_category"] == "application_active"


def test_migrate_legacy_stays_locked_while_the_program_works(legacy, capfd):
    # Only the command is killed. The yuki-core it started goes on reading the originals.
    (legacy.parent / "stop").touch()
    code = "import sys; from yuki.__main__ import main; sys.exit(main(sys.argv[1:]))"
    process = subprocess.Popen(
        [sys.executable, "-c", code, *MIGRATE],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))},
        stdout=subprocess.DEVNULL,
        start_new_session=True,
    )

    def free():
        with open(legacy.parent / "old.db.application.lock", "ab") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
        return True

    try:
        deadline = time.monotonic() + 20
        while not (legacy.parent / "stopped").exists():
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
        process.kill()
        process.wait()
        assert not free()
        assert main(MIGRATE) == 1
        assert reported(capfd)["error_category"] == "import_active"
        (legacy.parent / "go").touch()
        while not free():
            assert time.monotonic() < deadline
            time.sleep(0.02)
    finally:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
    assert main(MIGRATE) == 0
    assert left(legacy) == ["model_profiles.toml", "yuki-core", "yuki-core-models"]


def test_migrate_legacy_finishes_a_cleanup_that_was_interrupted(legacy, capfd):
    from yuki import deployment_cli

    assert main(MIGRATE) == 0
    work = legacy / ".yuki-core-models.import"
    deployment_cli._begin(work)
    (work / "environment.json").write_text(SECRET)
    # One that was not named yet.
    deployment_cli._begin(legacy / ".yuki-core-models.import-unused")
    capfd.readouterr()
    assert main(MIGRATE) == 0
    assert json.loads(capfd.readouterr().out)["replayed"] is True
    assert left(legacy) == ["model_profiles.toml", "yuki-core", "yuki-core-models"]


def test_migrate_legacy_removes_nothing_it_did_not_make(legacy, capfd):
    work = legacy / ".yuki-core-models.import"
    work.mkdir(0o700)
    (work / "notes").write_text("someone else's")
    assert main(MIGRATE) == 1
    assert json.loads(capfd.readouterr().out)["error_category"] == "foreign_import_file"
    assert left(work) == ["notes"] and "yuki-core-models" not in left(legacy)


def test_migrate_legacy_needs_a_stopped_installation_and_a_copy_of_its_database(legacy, monkeypatch, capfd):
    from yuki import deployment_cli

    with open(legacy.parent / "old.db.application.lock", "ab") as running:
        fcntl.flock(running, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert main(MIGRATE) == 1
    assert json.loads(capfd.readouterr().out)["error_category"] == "application_active"

    def unsupported(*_):
        raise OSError(errno.ENOTSUP, "unsupported")

    with monkeypatch.context() as patched:
        patched.setattr(fcntl, "flock", unsupported)
        assert main(MIGRATE) == 1
    assert json.loads(capfd.readouterr().out)["error_category"] == "import_active"

    def full(*_):
        raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as patched:
        patched.setattr(deployment_cli, "_copy_stopped", full)
        assert main(MIGRATE) == 1
    assert json.loads(capfd.readouterr().out)["error_category"] == "legacy_database_unreadable"
    monkeypatch.setenv("DATABASE_URL", "sqlite:///absent.db")
    assert main(MIGRATE) == 1
    assert json.loads(capfd.readouterr().out)["error_category"] == "legacy_database_missing"
    assert left(legacy) == ["model_profiles.toml"] and not (legacy.parent / "legacy.jsonl").exists()


def test_migrate_legacy_leaves_no_capture_when_the_program_cannot_start(legacy, monkeypatch, capfd):
    monkeypatch.setenv("YUKI_CORE_BIN", str(legacy.parent / "missing"))
    try:
        code = main(MIGRATE)
    except (RuntimeError, SystemExit):
        code = 1
    assert code != 0 and SECRET not in capfd.readouterr().out
    assert left(legacy) == ["model_profiles.toml"]


def test_the_credential_follows_no_redirect(host, monkeypatch, capsys):
    other = Host()
    try:
        host.redirect = other.url + "/admin/v1/health"
        assert main(["admin", "health"]) == 1
        assert len(host.requests) == 1 and not other.requests
        assert CREDENTIAL not in "".join(capsys.readouterr())
    finally:
        other.server.shutdown()
        other.server.server_close()


def test_a_reply_under_a_path_the_core_lacks_fails(core):
    with pytest.raises(AssertionError, match="no command"):
        core.reply("operator", "resident", "render", value={})
