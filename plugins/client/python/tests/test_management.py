"""The management half of the `yuki` command, against a loopback HTTP Host and a recording `yuki-core`."""

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID

import pytest

from yuki.__main__ import main

CREDENTIAL = "management-credential-for-tests-0000"
PERSON = "00000000-0000-4000-8000-000000000001"
SECRET = "value-that-must-stay-private"


class Host:
    """Answers each (method, path) with a prepared (status, body) and records what it was sent."""

    def __init__(self):
        self.answers, self.requests = {}, []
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
                self.send_response(status)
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
    capsys.readouterr()
    for action in ("validate", "test", "docs"):
        assert main(["plugin", action, "."]) == 1
        output = capsys.readouterr()
        assert not output.out and f"yuki plugin {action} 不可用" in output.err


def test_model_views(host, capsys):
    host.reply(
        "GET",
        "models",
        {
            "valid": True,
            "document": {"profiles": {"main": {"model": "m", "max_retries": 1}}, "routes": {"chat_agent": "main"}},
            "task_requirements": {"chat_agent": ["tools"]},
            "profile_schema": {"properties": {"model": {}, "base_url": {"default": ""}}},
            "resolved_profiles": {"main": {"base_url": "http://model", "model": "m2"}},
        },
    )
    stats = {"invocations": 2, "total_tokens": 30, "sources": "extra"}
    host.reply("GET", "models/stats", {"summary": stats, "groups": [{"task": "chat_agent", "stats": stats}]})
    assert main(["model", "routes"]) == 0
    assert shown(capsys) == {
        "chat_agent": {"profile_id": "main", "fallback_profile_ids": None, "required_capabilities": ["tools"]}
    }
    assert main(["model", "profiles"]) == 0
    assert shown(capsys) == {"main": {"id": "main", "base_url": "http://model", "model": "m2", "max_retries": 1}}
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
