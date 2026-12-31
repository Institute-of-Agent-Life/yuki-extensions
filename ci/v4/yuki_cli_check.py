"""The `yuki` management command: its unit tests in the locked environment, then the real command on a real Host.

The client and env packages and the Plugin API 10 SDK lie in separate folders, as installed wheels may, so each run
also imports one `yuki` out of all three. The Host part needs the pinned candidate of YUKI_HOST_BINARY, _SHA256 and
_COMMIT; without one it is recorded as not run. The start after an import of models also needs deploy/start.sh of that
commit, which YUKI_HOST_START names. The one model that is configured is at an address where nothing answers.
"""
from contextlib import closing, contextmanager
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import secrets
import select
import shutil
import sqlite3
import subprocess
import sys
import xml.etree.ElementTree as ET
from uuid import uuid4

import language_runner as lr

START = "YUKI_HOST_START"

CLIENT, ENV = "plugins/client/python", "plugins/env/python"
API10, ECHO = "compat/plugin-api10", "com.example.echo"
SUITE = "test_management.py"
# The stand-in core of those tests parses with this table, which must be the pinned Host's own.
TABLE, PARSER = "core_commands.json", "core_commands.py"
HOST = ("YUKI_HOST_BINARY", "YUKI_HOST_SHA256", "YUKI_HOST_COMMIT")
CAPABILITIES = [
    "control.character.mutate", "control.character.read", "control.config.file.content.read", "control.health.read",
    "control.operation.read",
    "control.plugin.read", "control.system.read", "identity.binding.read", "identity.person.create",
    "identity.person.disable", "identity.person.forget", "identity.person.read", "identity.person.rename",
]
TASKS = ("chat_agent", "memory_dream", "memory_extraction", "memory_self_reflection", "plugin_agent_session",
         "utility_structured")
MODELS = """schema_version = 3

[profiles.only]
provider = "openai_compatible"
protocol = "chat_completions"
base_url = "http://127.0.0.1:9/v1"
api_key_env = ""
model = "nobody-answers"
timeout_seconds = 5.0
max_retries = 0
default_temperature = 0.1
default_max_output_tokens = 1024
structured_output_mode = "function_tool"
capabilities = ["tools"]

[routes]
""" + "".join(f'{task} = "only"\n' for task in TASKS)
TESTS = (
    "import sys, pytest\n"
    "def local(event, args):\n"
    "    if event == 'socket.connect' and args[1][0] != '127.0.0.1': raise RuntimeError('loopback only')\n"
    "sys.addaudithook(local)\n"
    "sys.path[:0] = sys.argv[1:4]; del sys.argv[1:4]\n"
    "raise SystemExit(pytest.main(sys.argv[1:]))\n"
)
COMMAND = (
    "import sys\n"
    "sys.path[:0] = sys.argv[1:4]; del sys.argv[1:4]\n"
    "from yuki.__main__ import main\n"
    "raise SystemExit(main())\n"
)


def check(ok, label):
    if not ok:
        raise AssertionError(label)


class Host:
    """A fresh Host of the pinned binary, and the `yuki` command pointed at it."""

    def __init__(self, work, python, packages):
        self.binary = Path(os.environ[HOST[0]])
        with self.binary.open("rb") as stream:
            check(file_digest(stream, "sha256").hexdigest() == os.environ[HOST[1]], "host digest mismatch")
        self.work, self.python, self.packages = work, python, packages
        self.data, self.token = work / "data", secrets.token_urlsafe(36)
        self.profiles = work / "model_profiles.toml"
        self.base = dict(PATH=os.defpath, HOME=str(work), TMPDIR=str(work), LANG="C.UTF-8")
        work.mkdir()
        self.profiles.write_text(MODELS, encoding="utf-8")
        self.core("init", "--memory-mode", "lexical-only")
        config = self.data / "yuki.toml"
        config.write_text('operator_registry_file="operators.toml"\n' + config.read_text())
        (self.data / "operators.toml").write_text(
            f'[[operators]]\nprincipal_id="{uuid4()}"\ntoken_env="YUKI_TEST_OPERATOR"\n'
            f"capabilities={json.dumps(CAPABILITIES)}\n")
        self.url, self.runs = "http://127.0.0.1:9", []

    def core(self, *args):
        done = subprocess.run([self.binary, "--data", self.data, *args], cwd=self.work, env=self.base,
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        check(done.returncode == 0, "Host command failed: " + args[0])

    @contextmanager
    def running(self):
        env = {**self.base, "YUKI_TEST_OPERATOR": self.token, "MODEL_PROFILES_FILE": str(self.profiles)}
        with subprocess.Popen([self.binary, "--data", self.data, "run"], cwd=self.work, env=env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as server:
            try:
                check(select.select([server.stdout], [], [], 25)[0], "Host start timeout")
                boot = json.loads(server.stdout.readline())
                check(boot["status"] == "ready" and boot["listen"].startswith("127.0.0.1:"), "Host not ready")
                self.url = "http://" + boot["listen"]
                yield
                self.core("operator", "shutdown")
                check(server.wait(timeout=15) == 0, "Host shutdown failed")
            finally:
                if server.poll() is None:
                    server.kill()
                    server.wait(timeout=10)

    def yuki(self, *args, code=0, **env):
        """The command's standard output as JSON where it is JSON, and its standard error."""
        settings = dict(ADMIN_API_URL=self.url, YUKI_CONTROL_CREDENTIAL=self.token, NO_PROXY="127.0.0.1",
                        YUKI_CORE_BIN=str(self.binary), YUKI_CORE_DATA=str(self.data))
        done = subprocess.run([self.python, "-I", "-B", "-c", COMMAND, *self.packages, *args], cwd=self.work,
                              env={**self.base, **settings, **env}, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=90)
        for hidden in (self.token, *env.values()):
            check(hidden not in done.stdout + done.stderr, "the command printed a secret")
        self.runs.append({"argv": list(args), "code": done.returncode})
        check(done.returncode == code, f"yuki {' '.join(args)}: exit {done.returncode}, {done.stderr[-400:]}")
        try:
            return json.loads(done.stdout), done.stderr
        except ValueError:
            return done.stdout, done.stderr


def same_commands(host, table):
    """The stand-in core of the tests accepts exactly what this Host's parser accepts."""
    done = subprocess.run([host.binary, "command-tree"], cwd=host.work, env=host.base, stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=20)
    check(done.returncode == 0, "the Host prints its command tree")
    real, kept = json.loads(done.stdout), json.loads(table.read_text(encoding="utf-8"))
    if found := differences(real, kept):
        raise AssertionError(f"{CLIENT}/tests/{TABLE} is not this Host's command tree: {'; '.join(found)}. "
                             "Replace it with the output of `yuki-core command-tree`")


def differences(real, kept, path="yuki-core"):
    """Each command the Host's tree and the table do not have in common, and each that takes something else."""
    ours, theirs = real.get("commands", {}), kept.get("commands", {})
    found = [f"`{path}` takes other {part} in the Host" for part in ("options", "arguments")
             if real.get(part) != kept.get(part)]
    for name in sorted({*ours, *theirs}):
        if name not in theirs:
            found.append(f"`{path} {name}` is only in the Host")
        elif name not in ours:
            found.append(f"`{path} {name}` is only in the table")
        else:
            found += differences(ours[name], theirs[name], f"{path} {name}")
    return found


def scene(host):
    check(host.yuki("init-db", "--character-name", "小雪")[0]["display_name"] == "小雪",
          "init-db migrates a stopped Host's data and prints its character alone")
    empty = str(host.work / "empty")
    check(host.yuki("init-db", YUKI_CORE_DATA=empty)[0] == "" and (host.work / "empty/core.sqlite").is_file(),
          "init-db prepares an empty directory and prints nothing")
    check(host.yuki("init-db", "--character-name", "小雪", YUKI_CORE_DATA=empty)[0]["display_name"] == "小雪",
          "and the core loads it again")
    _, error = host.yuki("memory", "resident", "status", code=1)
    check("yuki-core" in error, "a stopped Host is reported")
    with host.running():
        host.yuki("admin", "health")
        check(host.yuki("plugin", "list")[0] == [], "no plugin is installed")
        made, _ = host.yuki("admin", "person", "create", "--display-name", "甲")
        person = made["resource_id"]
        host.yuki("admin", "person", "rename", person, "乙")
        shown, _ = host.yuki("admin", "person", "show", person)
        check("乙" in json.dumps(shown, ensure_ascii=False), "the rename is visible")
        _, error = host.yuki("admin", "person", "disable", person, "--revision", "999", code=1)
        check("version_conflict" in error, "a stale revision is refused")
        host.yuki("admin", "binding", "list", "--person", person)

        character, _ = host.yuki("init-db", "--character-name", "另一個")
        check(character["display_name"] == "小雪", "only the first name initializes the character")
        routes, _ = host.yuki("model", "routes")
        check(sorted(routes) == sorted(TASKS) and all(
            (route["profile_id"], route["fallback_profile_ids"]) == ("only", []) for route in routes.values()),
              "the routes and their fallbacks come from one Host")

        own = f"sqlite+aiosqlite:///{host.data / 'core.sqlite'}"
        status, _ = host.yuki("memory", "resident", "status", "--database-url", own)
        check(status["due_owners"] == 0, "nothing is due")
        _, error = host.yuki("memory", "resident", "status", "--database-url", "sqlite:///other.db", code=1)
        check("只能有一个写入者" in error, "another database is refused")
        shown, _ = host.yuki("memory", "resident", "show", "--self", "--content")
        check((shown["owner"], shown["explicit_fact_ids"], shown["content"]) == ("self:self", [], {}),
              "the SELF set is readable")
        for layer in ("resident", "episodes"):
            rendered, _ = host.yuki("memory", layer, "check")
            check(rendered["unstable"] == [], "every conversation renders the same twice")
        refused, _ = host.yuki("memory", "resident", "set", "--self", "--facts", "999", code=1)
        check(refused["error"], "an unknown fact is refused")
        plan = host.work / "episodes.json"
        made, _ = host.yuki("memory", "episodes", "generate", "--all", "--out", str(plan))
        check(made["planned"] == 0 and plan.is_file(), "an empty plan is written")
        check(host.yuki("memory", "episodes", "apply", str(plan))[0] == {"applied": [], "rejected": []},
              "an empty plan applies")
        target = ("--person", person, "--audience", "public")
        check(host.yuki("memory", "profile", "show", *target)[0]["current_version"] == 0, "no profile yet")
        for action in ("lock", "unlock"):
            locked, _ = host.yuki("memory", "profile", action, *target)
            check(locked["locked"] is (action == "lock"), "the profile lock follows the command")
        refused, _ = host.yuki("memory", "profile", "rollback", *target, "--to", "9", code=1)
        check(refused == {"error": "unknown_version"}, "an unknown version is refused")

        value = secrets.token_urlsafe(24)
        setting = ("secret", "set", person, "TOKEN", "--from-env", "SOURCE")
        host.yuki(*setting, SOURCE=value)
        stored = host.work / "command.secrets.json"
        check(stored.stat().st_mode & 0o777 == 0o600, "the secret file is private")
        kept = json.loads(stored.read_text())
        # The id is the Host's own mark of this save. A later delete names the save by it.
        mark = kept.get(person, {}).get("TOKEN", {}).get("id")
        check(isinstance(mark, str) and mark and kept == {person: {"TOKEN": {"id": mark, "value": value}}},
              "the secret is stored")
        revision = json.loads(subprocess.run(
            [host.binary, "--data", host.data, "operator", "person", "get", person], env=host.base,
            capture_output=True, timeout=20, check=True).stdout)["revision"]
        host.yuki("admin", "person", "disable", person, "--revision", str(revision))
        _, error = host.yuki(*setting, code=1, SOURCE=value + "2")
        check("需要当前可用的本人身份" in error, "a disabled person stores nothing")
        host.yuki("admin", "person", "forget", person)
        check(json.loads(stored.read_text()) == {}, "forgetting the person clears the stored secret")

        host.yuki("gateway", "doctor", "--provider", "snowluma")
        plugin = str(host.work / ECHO)
        check(host.yuki("plugin", "validate", plugin)[0]["id"] == ECHO, "a plugin's manifest is read")
        check(host.yuki("plugin", "test", plugin)[0]["passed"], "upstream's example passes the plugin contract")
        _, error = host.yuki("runtime", "snapshot", code=1)
        check("不可用" in error, "the missing runtime settings are named")
        _, error = host.yuki("memory", "audit", "--database-url", own, code=1)
        check("不可用" in error, "a missing operation is named")
    return {"status": "passed", "commit": os.environ[HOST[2]], "runs": host.runs}


# A stopped Python Yuki 4.2.1, with what `yuki-core upgrade` and the import read of its database.
STOPPED = """
CREATE TABLE alembic_version(version_num TEXT PRIMARY KEY);
INSERT INTO alembic_version VALUES('0187');
CREATE TABLE persons(id TEXT PRIMARY KEY,enabled INTEGER,revision INTEGER);
INSERT INTO persons VALUES('alive',1,4);
CREATE TABLE accounts(id TEXT PRIMARY KEY,platform TEXT,external_account_id TEXT);
INSERT INTO accounts VALUES('a','qq','123');
CREATE TABLE account_assignments(id TEXT PRIMARY KEY,account_id TEXT,kind TEXT,person_id TEXT,status TEXT);
INSERT INTO account_assignments VALUES('x','a','person','alive','active');
CREATE TABLE spaces(id TEXT PRIMARY KEY,enabled INTEGER);
INSERT INTO spaces VALUES('group',1);
CREATE TABLE space_bindings(id TEXT PRIMARY KEY,space_id TEXT,platform TEXT,external_space_id TEXT);
INSERT INTO space_bindings VALUES('binding','group','qq','111');
CREATE TABLE canonical_conversations(id TEXT PRIMARY KEY,kind TEXT,space_id TEXT,generation INTEGER,person_id TEXT);
INSERT INTO canonical_conversations VALUES('scene','group','group',3,NULL);
CREATE TABLE chat_events(id INTEGER PRIMARY KEY,canonical_conversation_id TEXT,author_person_id TEXT,
    content TEXT,occurred_at TEXT,reply_to_event_id INTEGER);
INSERT INTO chat_events VALUES(1,'scene','alive','hello','2025-11-01T00:11:22Z',NULL);
CREATE TABLE memory_facts(id INTEGER PRIMARY KEY,kind TEXT,scope_type TEXT,canonical_subject_person_id TEXT,
    status TEXT,content TEXT,canonical_subject_space_id TEXT,canonical_visibility_person_id TEXT,
    canonical_visibility_space_id TEXT);
CREATE TABLE memory_evidence(id INTEGER PRIMARY KEY,fact_id INTEGER,event_id INTEGER);
CREATE TABLE memory_distill_pending(fact_id INTEGER PRIMARY KEY);
CREATE TABLE skills(id TEXT PRIMARY KEY,version INTEGER,teacher_person_id TEXT);
CREATE TABLE skill_versions(id INTEGER PRIMARY KEY,skill_id TEXT,version INTEGER,author_person_id TEXT,
    source_event_id INTEGER);
CREATE TABLE character_profile(id TEXT PRIMARY KEY,display_name TEXT);
INSERT INTO character_profile VALUES('character','Mio');
CREATE TABLE runtime_config_overrides(id INTEGER PRIMARY KEY,version INTEGER NOT NULL,config_key TEXT NOT NULL,
    scope_type TEXT NOT NULL,value_json TEXT NOT NULL,apply_mode TEXT NOT NULL,canonical_person_id TEXT,
    canonical_space_id TEXT);
INSERT INTO runtime_config_overrides VALUES(1,1,'llm.max_output_tokens','global','771','hot',NULL,NULL);
"""
# What the start script calls. Only root can give files away. A test it makes as the Host's account is made as this
# one. Before the Host runs, the core says whether it reads the connection it is given; then it listens on loopback.
STAND_INS = {
    "chown": "exit 0",
    "setpriv": 'while [ "${1#--}" != "$1" ]; do shift; done\nexec "$@"',
    "python": 'exec "$REAL_PYTHON" "$@"',
    "yuki-core": """for last; do :; done
if [ "$last" = run ]; then
    sed 's/0\\.0\\.0\\.0:8080/127.0.0.1:0/' "$APP/data/yuki.toml" > "$APP/data/listen.new"
    mv "$APP/data/listen.new" "$APP/data/yuki.toml"
    for asked in right wrong; do
        "$REAL_CORE" --data "$APP/data" check-install < "$APP/../$asked.json" > "$APP/../$asked.answer"
    done
fi
exec "$REAL_CORE" "$@\"""",
}


class Stopped(Host):
    """A stopped Python deployment directory, which the start script starts with the pinned Host."""

    def __init__(self, host, script):
        root = host.work.with_name("joined")
        self.binary, self.python, self.packages, self.token = host.binary, host.python, host.packages, host.token
        self.work, self.data, self.runs, self.url = root / "app", root / "app/data", [], "http://127.0.0.1:9"
        for name in ("app/data", "app/webui-config", "app/config", "app/character", "bin", "bundled"):
            (root / name).mkdir(parents=True)
        for name, body in STAND_INS.items():
            (root / "bin" / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
            (root / "bin" / name).chmod(0o755)
        self.base = {**host.base, "PATH": f"{root / 'bin'}{os.pathsep}{os.defpath}", "HOME": str(root)}
        self.script, self.key = root / "start.sh", secrets.token_urlsafe(24)
        text = script.read_text(encoding="utf-8")
        for name, value in (("app", self.work), ("bundled", root / "bundled")):
            line, = (line for line in text.splitlines() if line.startswith(name + "=/"))
            text = text.replace(line, f"{name}='{value}'", 1)
        self.script.write_text(text, encoding="utf-8")
        with closing(sqlite3.connect(self.data / "yuki.db")) as db:
            db.executescript(STOPPED)
        self.models = self.work / "webui-config/model_profiles.toml"
        self.models.write_text(MODELS.replace('api_key_env = ""', 'api_key_env = "SAVED_KEY"'), encoding="utf-8")
        keys = self.models.with_name("model_profiles.secrets.json")
        keys.write_text(json.dumps({"version": 1, "keys": {"SAVED_KEY": self.key}}), encoding="utf-8")
        keys.chmod(0o600)
        (self.work / "character/SOUL.md").write_text("Mio.\n", encoding="utf-8")
        (self.work / "config/operators.toml").write_text(
            f'[[operators]]\nprincipal_id="{uuid4()}"\ntoken_env="YUKI_TEST_OPERATOR"\n'
            f"capabilities={json.dumps(CAPABILITIES)}\n", encoding="utf-8")
        connection = dict(protocol="chat_completions", provider="openai_compatible", base_url="http://127.0.0.1:9/v1",
                          model="nobody-answers")
        for name, key in (("right", self.key), ("wrong", self.key + "x")):
            (root / f"{name}.json").write_text(json.dumps({**connection, "api_key": key}), encoding="utf-8")
            (root / f"{name}.json").chmod(0o600)

    @contextmanager
    def running(self):
        env = {**self.base, "APP": str(self.work), "REAL_CORE": str(self.binary), "REAL_PYTHON": sys.executable,
               "YUKI_TEST_OPERATOR": self.token, "MODEL_PROFILES_FILE": "webui-config/model_profiles.toml",
               "CONTROL_OPERATORS_FILE": "config/operators.toml", "SOUL_FILE": "character/SOUL.md",
               # The fixture's database has not all that a live takeover reads.
               "YUKI_UPGRADE_HISTORY_ONLY": "yes"}
        with open(self.work.parent / "errors", "wb") as errors, subprocess.Popen(
                ["sh", str(self.script)], cwd=self.work, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=errors, bufsize=0) as server:
            boot = {}
            try:
                while boot.get("status") != "ready":
                    line = server.stdout.readline() if select.select([server.stdout], [], [], 60)[0] else b""
                    said = (self.work.parent / "errors").read_text(encoding="utf-8").replace(self.key, "***")
                    check(line, "the start script does not reach the Host: " + said[-600:])
                    try:
                        boot = json.loads(line)
                    except ValueError:
                        continue
                self.url = "http://" + boot["listen"]
                yield
                self.core("operator", "shutdown")
                check(server.wait(timeout=15) == 0, "Host shutdown failed")
            finally:
                if server.poll() is None:
                    server.kill()
                    server.wait(timeout=10)

    def answer(self, name):
        return json.loads((self.work.parent / f"{name}.answer").read_text())


def start_after_import(host, script):
    """`yuki admin model migrate-legacy` with the real core, then the real start script on what it left."""
    place = Stopped(host, script)
    original, database = place.models.read_bytes(), (place.data / "yuki.db").read_bytes()
    made, _ = place.yuki("admin", "model", "migrate-legacy")
    check(made["ok"] and made["status"] == "reconciled", "the stopped installation's models are imported")
    check(place.key not in json.dumps(made), "the import repeats no key")
    check((place.models.read_bytes(), (place.data / "yuki.db").read_bytes()) == (original, database),
          "the originals stay for the previous image")
    imported = place.work / "webui-config/yuki-core/model_profiles.toml"
    written = imported.read_bytes()
    with place.running():
        check(place.answer("right") == {"ok": True}, "the started Host reads the imported model and its key")
        check(place.answer("wrong") == {"ok": False, "file": "secrets", "field": "api_key"},
              "the key comes from the imported secrets")
        routes, _ = place.yuki("model", "routes")
        profiles, _ = place.yuki("model", "profiles")
        used = {task: profiles[routes[task]["profile_id"]]["default_max_output_tokens"]
                for task in ("chat_agent", "memory_dream")}
        check(used == {"chat_agent": 771, "memory_dream": 1024},
              "the running Host has the setting that only the import took over")
    check(imported.read_bytes() == written, "the start keeps the imported file")
    check(place.key not in (place.work.parent / "errors").read_text(encoding="utf-8"), "the start prints no key")
    return {"status": "passed", "used": used, "runs": place.runs}


def verify(root, output):
    place = lr.formal_place("ext-039-yuki", root=root, scope=(CLIENT, ENV))
    try:
        place.require(("python", "uv"))
        runtime = place.work / "runtime"
        python = lr.env_python(runtime)
        place.run(["uv", "venv", "--python", lr.interpreter(place.lock, place), runtime], place.work)
        locked = root / CLIENT / "requirements-linux-amd64.txt"
        place.run(["uv", "pip", "install", "--python", python, "--require-hashes", "--only-binary", ":all:",
                   "-r", locked], place.work)
        packages = [place.work / "client", place.work / "env", place.work / "api10"]
        shutil.copytree(root / CLIENT / "yuki", packages[0] / "yuki")
        shutil.copytree(root / ENV / "src/yuki", packages[1] / "yuki")
        shutil.copytree(root / API10 / "src", packages[2])
        test, xml = place.work / SUITE, place.work / "tests.xml"
        for name in (SUITE, TABLE, PARSER):
            shutil.copyfile(root / CLIENT / "tests" / name, place.work / name)
        place.run([python, "-I", "-B", "-c", TESTS, *packages, "-q", "-p", "no:cacheprovider", "--tb=short",
                   "--junitxml", xml, "-o", "asyncio_mode=auto", test], place.work)
        cases = list(ET.parse(xml).iter("testcase"))
        check(cases and all(case.find("skipped") is None for case in cases), "incomplete yuki command suite")
        report = {"lock": sha256(locked.read_bytes()).hexdigest(), "tests": [case.attrib["name"] for case in cases]}
        missing = [name for name in HOST if not os.environ.get(name)]
        if missing:
            report["host"] = {"status": "not_run", "reason": "no pinned Host: " + ", ".join(missing)}
        else:
            host = Host(place.work / "host", python, packages)
            same_commands(host, place.work / TABLE)
            shutil.copytree(root / API10 / "examples/plugins" / ECHO, host.work / ECHO)
            report["host"] = scene(host)
            script = os.environ.get(START)
            report["start_after_import"] = (start_after_import(host, Path(script)) if script else
                                            {"status": "not_run", "reason": f"no start script of that Host: {START}"})
        (output / "yuki-command.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    finally:
        place.reclaim()
    check(not (place.escapes() or place.residue() or place.left_running), "the yuki command left resources")
    return report
