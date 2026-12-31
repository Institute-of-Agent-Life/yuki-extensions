"""Run the installer against independently pinned, signed, clean producer packages."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import select
import shutil
import signal
import socket
import subprocess
import threading
import time
import tomllib
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import build_opener, ProxyHandler

from package import build


def prepare(root, output):
    if any(os.environ.get(f"YUKI_SETUP_BASE_1_{minor}") for minor in (1, 2, 3, 4)):
        return runpy.run_path(str(root / "tests/peers/setup_published.py"))["verify_minors"](root, output)
    if os.environ.get("YUKI_STABLE_BASE_ZIP"):
        return runpy.run_path(str(root / "tests/peers/setup_published.py"))["verify"](root, output)

    work=output/"work";work.mkdir()
    pkg=output/"packages"
    release=build(root,"yuki-setup",pkg)
    exe=pkg/("yuki-setup.exe" if os.name=="nt" else "yuki-setup")
    oci=Path(os.environ["YUKI_CORE039_OCI"]);native=Path(os.environ["YUKI_CORE039_NATIVE"])
    pins=root/"tools/yuki-setup/inputs"
    pin=json.loads((pins/"source.lock.json").read_bytes())
    native_pin=json.loads((pins/"native.lock.json").read_bytes())
    optional=json.loads((pins/"web-fetch.lock.json").read_bytes())
    actions=[]
    secret="fixture-secret-reference-preserve"
    def setup(command, location, archive, *options, success=True):
        r=subprocess.run([exe,command,"--archive",archive,"--dir",location,*options],capture_output=True,text=True,timeout=120)
        actions.append({"command":command,"options":[str(v) for v in options],"success":r.returncode==0,"stdout":r.stdout,"stderr":r.stderr})
        if secret in r.stdout+r.stderr:raise AssertionError("installer printed private fixture value")
        if (r.returncode==0)!=success:raise RuntimeError(f"unexpected {command} exit {r.returncode}: {r.stderr}")
    kit=work/"direct"
    setup("init",kit,oci,"--profile","direct","--entry","local","--core",pin["core_version"])
    original=(kit/"compose.yaml").read_text(encoding="utf-8")
    template, count = re.subn(r"^name: yuki-[0-9a-f]{32}\n", "", original, flags=re.MULTILINE)
    assert count == 1 and template == (root/"deploy/compose/direct.yaml").read_text(encoding="utf-8")
    assert pin["image_digest"] in original and "pull_policy: never" in original
    assert all(word not in original.lower() for word in ("napcat","monty","qq","docker.sock","execd","depends_on"))
    (kit/"compose.yaml").write_text("# operator comment\n"+original,encoding="utf-8",newline="\n")
    comments=(kit/"compose.yaml").read_bytes()
    existing=f'# hand maintained\r\nNAPCAT_HOME=old-value\r\nOPENAI_KEY_REF={secret}\r\nYUKI_TIMEZONE=UTC   # keep me\r\n'
    (kit/".env").write_bytes(existing.encode())
    setup("init",kit,oci,"--timezone","Asia/Shanghai")
    assert (kit/".env").read_bytes()==existing.replace("=UTC","=Asia/Shanghai").encode()
    assert (kit/"compose.yaml").read_bytes()==comments
    setup("doctor",kit,oci,"--timezone","Asia/Shanghai")
    for name,options in [("missing-Monty",["--profile","code"]),("missing-gateway",["--plugin","snowluma"]),
                         ("nonlocal",["--entry","external"]),("wrong-core",["--core","other"])]:
        dest=work/name;setup("init",dest,oci,*options,success=False)
        assert not dest.exists()
    foreign=work/"foreign";foreign.mkdir()
    (foreign/"compose.yaml").write_text("services: {foreign: {image: operator}}",encoding="utf-8")
    setup("init",foreign,oci,success=False)
    assert "foreign:" in (foreign/"compose.yaml").read_text() and not (foreign/".env").exists()
    corrupt=work/"bad.oci";corrupt.write_bytes(b"wrong candidate")
    setup("doctor",kit,corrupt,success=False)
    installed=work/"native"
    setup("native",installed,native)
    setup("native",installed,native,success=False)
    host=installed/"bin"/("yuki-core.exe" if os.name=="nt" else "yuki-core")
    info=json.loads((installed/"candidate.json").read_bytes())
    target=info["os"]+"/"+info["arch"]
    assert hashlib.sha256(host.read_bytes()).hexdigest()==native_pin["native"][target]["binary_sha256"]
    owner=work/"isolated-owner"
    def cli(*args):
        return subprocess.run([host,"--data",owner,*args],capture_output=True,text=True,check=True,timeout=20)
    cli("init")
    soul=owner/"SOUL.md"
    soul.write_bytes(b"# Operator fixture\n")
    again=subprocess.run([host,"--data",owner,"init"],capture_output=True,text=True,timeout=20)
    assert again.returncode!=0 and "preserves existing yuki.toml" in again.stderr and soul.read_bytes()==b"# Operator fixture\n"
    with (output/"native-host.txt").open("wb") as log:
        proc=subprocess.Popen([host,"--data",owner,"run"],stdout=log,stderr=log,cwd=work)
    try:
        until=time.monotonic()+15;listen=None
        while time.monotonic()<until and not listen:
            for line in (output/"native-host.txt").read_bytes().splitlines():
                try:listen=json.loads(line).get("listen")
                except ValueError:pass
            time.sleep(.05)
        if not listen:raise RuntimeError("native candidate did not become ready")
        opener=build_opener(ProxyHandler({}))
        with opener.open(f"http://{listen}/readyz",timeout=5) as r:
            ready=json.loads(r.read())
        assert ready["ready"] is True
        empty=subprocess.run([host,"--data",owner,"operator","host","status"],capture_output=True,text=True,timeout=10)
        assert empty.returncode!=0 and "plugin host not configured" in empty.stderr
        status={"configured":False,"operator":json.loads(empty.stderr)}
        cli("operator","shutdown");proc.wait(timeout=10)
    finally:
        if proc.poll() is None:proc.kill();proc.wait()
    # Add one explicitly supplied candidate. The same host must negotiate its real executable.
    other=work/"selected"
    setup("native",work/"wrong-plugin",native,"--plugin","web-fetch","--plugin-file",corrupt,success=False)
    assert not (work/"wrong-plugin").exists()
    plugin_path=Path(os.environ["YUKI_SETUP_WEB_FETCH"])
    setup("native",other,native,"--plugin","web-fetch","--plugin-file",plugin_path)
    owner=other/"owner";host=other/"bin/yuki-core.exe"
    with (output/"optional-host.txt").open("wb") as log:
        proc=subprocess.Popen([host,"--data",owner,"run"],cwd=work,stdout=log,stderr=log)
    try:
        end=time.monotonic()+20
        while time.monotonic()<end:
            r=subprocess.run([host,"--data",owner,"operator","host","status"],capture_output=True,text=True,timeout=10)
            if not r.returncode:
                active=json.loads(r.stdout)
                if any(p["online"] for p in active["plugins"]):break
            time.sleep(.1)
        else:raise RuntimeError("selected native web-fetch did not negotiate")
        assert len(active["plugins"])==1
        cli("operator","shutdown");proc.wait(timeout=10)
    finally:
        if proc.poll() is None:proc.kill();proc.wait()
    return "setup-install.json",{"status":"PASS","card_status":"OFFLINE_SETUP_ON_UNPUBLISHED_SIGNED_CANDIDATE",
        "source_commit":pin["source_commit"],"handoff_commit":native_pin["handoff_commit"],
        "installer_sha256":release["artifacts"][exe.name],"oci_sha256":pin["archive_sha256"],
        "image":pin["image_digest"],"native":native_pin["native"][target],"sdk_versions":info["sdk_versions"],
        "schema_sha256":info["host_schema_sha256"],"ready_without_optional_gateways":ready,
        "host_status":status,"existing_soul_preserved":True,"operator_comments_and_napcat_reference_preserved":True,
        "compose":original,"actions":actions,"selected_plugin":{"source_commit":optional["source_commit"],"binary_sha256":optional["binary_sha256"],"consumer_sdk_sha256":optional["consumer_sdk_sha256"],"host_sdk_sha256":info["members"]["sdk/yuki-plugin-sdk-1.0.0-alpha.2.crate"]["sha256"],"host_status":active},"pending":"Full external ingress/optional packages and launched Compose need their actual producer/runtime."}


def run(root, output):
    def peer(name):
        return runpy.run_path(str(root / "tests" / "peers" / f"setup_{name}.py"))["verify"]

    compose_out = output / "compose"
    if os.environ.get("YUKI_CORE039_OCI") and shutil.which("docker"):
        compose = peer("compose")(root, compose_out)
    else:
        compose = {"status": "not_run", "reason": "Requires Docker Compose and YUKI_CORE039_OCI"}

    if os.environ.get("YUKI_STABLE_BASE_ZIP"):
        native_out = output / "native"
        native_out.mkdir()
        package_dir = compose_out / "packages" if compose["status"] == "PASS" else None
        _, native = peer("published")(root, native_out, package_dir)
    else:
        native = {"status": "not_run", "reason": "Requires YUKI_STABLE_BASE_ZIP for this platform"}

    built = compose_out / "packages/yuki-setup"
    _, upstream = deployment(root, output / "deployment", built if built.is_file() else None)

    return "setup-install.json", {
        "status": "BLOCKED",
        "card_status": "AWAITING_OPTIONAL_SERVICE_RUNTIME",
        "deployment": upstream,
        "compose": compose,
        "native": native,
        "snowluma": {
            "status": "not_run",
            "reason": "The card lacks an imported compatible SnowLuma image, a readiness test that can run before QQ login, and an authorized runner for the image's ptrace and seccomp requirements.",
        },
    }


def managed(root, output, binary=None):
    """Run the current installer contract independently of legacy release archives."""
    import sys
    sys.path.insert(0, str(root / "ci/v4"))
    from manager_check import verify
    return "managed-updates.json", verify(root, output, ["040"], binary)


def deployment(root, output, binary=None):
    """Hand `yuki setup` the arguments upstream's install.sh and install.ps1 send it, on local directories only."""
    output.mkdir(parents=True, exist_ok=True)
    if binary is None:
        package = output / "packages"
        build(root, "yuki-setup", package)
        binary = package / ("yuki-setup.exe" if os.name == "nt" else "yuki-setup")
    binary = Path(binary).resolve()
    work = output / "work"
    work.mkdir()
    # Nothing of this process's own settings may reach the actions.
    clean = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR") if key in os.environ}

    def setup(*args, body=None, env=None, code=0):
        r = subprocess.run([binary, *map(str, args)], input=None if body is None else json.dumps(body), text=True,
                           encoding="utf-8", capture_output=True, timeout=120, cwd=work, env={**clean, **(env or {})})
        assert r.returncode == code, (args, r.returncode, r.stderr)
        assert "fixture-secret" not in r.stdout + r.stderr, f"{args[0]} printed a credential"
        return r

    setup.binary = binary

    def tree(folder):
        return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}

    scenes = {}
    for scene in (platforms_scene, configure_scene, environment_scene, pairing_scene,
                  verify_scene, wizard_scene):
        scenes[scene.__name__.removesuffix("_scene")] = scene(work, setup, tree)
    return "setup-deployment.json", {"status": "PASS", "scenes": scenes}


def platforms_scene(work, setup, tree):
    place = work / "platforms"
    (place / "data").mkdir(parents=True)
    env = place / ".env"
    env.write_text("# mine\nFEISHU_APP_ID=cli_lark\nFEISHU_APP_SECRET=fixture-secret-lark\n"
                   "FEISHU_DOMAIN=https://open.larksuite.com\nCOMPOSE_PROFILES=snowluma\nUNKNOWN=kept\n", encoding="utf-8")
    first = json.loads(setup("platforms-migrate", "--deployment-root", place).stdout)
    assert first == {"migrated": ["lark"], "preserved": False, "snowluma_vnc_host": "snowluma"}
    saved = tree(place)
    assert json.loads(saved["data/platforms.secrets.json"]) == {
        "version": 1, "keys": {"LARK_APP_SECRET": "fixture-secret-lark"}}
    assert b"fixture-secret" not in saved["data/platforms.toml"]
    assert b"# mine\n" in saved[".env"] and b"UNKNOWN=kept\n" in saved[".env"]
    if os.name != "nt":
        assert all((place / name).stat().st_mode & 0o777 == 0o600
                   for name in (".env", "data/platforms.toml", "data/platforms.secrets.json"))
    again = json.loads(setup("platforms-migrate", "--deployment-root", place).stdout)
    assert again == {"migrated": [], "preserved": True} and tree(place) == saved
    half = work / "platforms-half"
    half.mkdir()
    (half / ".env").write_text("FEISHU_APP_ID=cli_half\n", encoding="utf-8")
    setup("platforms-migrate", "--deployment-root", half, code=1)
    assert set(tree(half)) == {".env"}
    return {"first": first, "again": again, "unpaired": "refused, nothing written"}


def configure_scene(work, setup, tree):
    place = work / "configure"
    (place / "config").mkdir(parents=True)
    template = "# note\nYUKI_CHARACTER_NAME=Yuki\nLLM_MODEL=replace-with-model-name\nAUTOMATION_ENABLED=true\n"
    (place / ".env.example").write_text(template, encoding="utf-8")
    (place / "config/SOUL.md").write_text("{{name}}\n", encoding="utf-8")
    bundle = tree(place)
    answers = {"protocol": "chat_completions", "base_url": "https://api.example/v1", "api_key": "fixture-secret-key",
               "model": "local-test-model"}

    # yuki-core reads the files before they are written; this one says what `report` says and sends no request.
    core, report = work / ("core.cmd" if os.name == "nt" else "core.sh"), work / "core-report.json"
    core.write_text(f'@if not "%3"=="check-install" exit 1\n@type "{report}"\n' if os.name == "nt" else
                    f'#!/bin/sh\n[ "$3" = check-install ] || exit 1\ncat > /dev/null\ncat "{report}"\n',
                    encoding="utf-8")
    core.chmod(0o700)

    def configure(body, code=0):
        return setup("desktop-configure", "--deployment-root", place, body=body, code=code,
                     env={"YUKI_CORE_BIN": str(core)})

    for wrong in ({"base_url": "http://user:fixture-secret@host.docker.internal:12345/v1"},
                  {"protocol": "fixture-secret"}, {"extra": 1}):
        configure({**answers, **wrong}, code=1)
        assert tree(place) == bundle
    configure(answers, code=1)
    report.write_text('{"ok":false,"file":"models","field":"api_key"}', encoding="utf-8")
    assert "api_key" in configure(answers, code=1).stderr and tree(place) == bundle
    report.write_text('{"ok":true}', encoding="utf-8")
    first = json.loads(configure(answers).stdout)
    assert first == {"configured": True, "version": "4.2.1", "connection_check": None}
    saved = tree(place)
    assert set(saved) - set(bundle) == {".env", "character/SOUL.md", "data/yuki.toml",
                                        "webui-config/model_profiles.toml", "config/control-operators.toml"}
    assert [name for name, content in saved.items() if b"fixture-secret" in content] == [".env"]
    host = tomllib.loads(saved["data/yuki.toml"].decode())
    for key, name in (("model_profiles_file", "webui-config/model_profiles.toml"),
                      ("operator_registry_file", "config/control-operators.toml")):
        assert (place / "data" / host[key]).resolve() == (place / name).resolve()
    # What the user changes afterwards stays, whatever a second run is told.
    (place / ".env").write_bytes(saved[".env"].replace(b"NAME=Yuki", b"NAME=Mine"))
    (place / "character/SOUL.md").write_text("mine\n", encoding="utf-8")
    edited = tree(place)
    again = json.loads(configure({**answers, "model": "must-not-replace-existing"}).stdout)
    assert again["preserved"] is True and tree(place) == edited
    return {"first": first, "again": again, "written": sorted(set(saved) - set(bundle))}


def environment_scene(work, setup, tree):
    if os.name == "nt":
        assert json.loads(setup("environment-check", code=1).stdout) == {"ok": False, "error": "linux_host_required"}
        return {"status": "not_run", "reason": "The Manager's Unix socket is on Linux"}
    place = work / "environment"
    (place / "workspace").mkdir(parents=True)
    env = {"SANDBOX_SOCKET": "m.sock", "YUKI_RUNTIME_UID": str(os.geteuid())}

    def ask(*args, reply=None, code=0, **more):
        """One check, and what the Manager's socket received."""
        seen = []
        if reply is None:
            return json.loads(setup("environment-check", "--deployment-root", place, *args, env={**env, **more},
                                    code=code).stdout), seen
        with socket.socket(socket.AF_UNIX) as server:
            with contextlib.chdir(place):  # A socket's path is limited to about 100 bytes.
                Path("m.sock").unlink(missing_ok=True)
                server.bind("m.sock")
            server.listen()
            server.settimeout(60)

            def serve():
                connection, _ = server.accept()
                with connection, connection.makefile("rwb") as stream:
                    seen.append(json.loads(stream.readline()))
                    stream.write(json.dumps(reply).encode() + b"\n")

            worker = threading.Thread(target=serve, daemon=True)
            worker.start()
            result, _ = ask(*args, code=code, **more)
            worker.join(60)
        return result, seen

    assert ask(code=1, YUKI_RUNTIME_UID=str(os.geteuid() + 1))[0]["error"] == "bot_uid_required"
    assert ask(code=1)[0]["error"] == "artifact_lock_not_writable"
    (place / "workspace/.artifact.lock").touch()
    ready, seen = ask(reply={"ready": True, "workspace": "/workspace", "private_task": "not-public"})
    assert ready == {"ok": True, "uid": os.geteuid(), "manager": "connected", "workspace": "/workspace"}
    assert seen == [{"method": "environment_status", "args": {}, "request_id": "deployment-environment_status"}]
    assert ask(code=1)[0] == {"ok": False, "error": "manager_connection_failed"}  # the socket file is stale now
    waiting, _ = ask(reply={"ready": False, "workspace": "/workspace"}, code=1)
    assert waiting["error"] == "persistent_environment_not_ready"
    network, seen = ask("--network", "--url", "https://example.org/", reply={"stage": "ok", "status": 200})
    assert network["stage"] == "ok" and seen[0]["args"] == {"url": "https://example.org/"}
    ask("--network", reply={"stage": "dns"}, code=1)
    return {"ready": ready, "waiting": waiting, "network": network}


class Bot(BaseHTTPRequestHandler):
    """The Admin routes pairing uses, with one receipt for each request id as the Host keeps them."""
    protocol_version = "HTTP/1.1"
    person = "11111111-1111-4111-8111-111111111111"

    def log_message(self, *_):
        pass

    def answer(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def allowed(self):
        if self.headers["Authorization"] == "Bearer " + self.server.token:
            return True
        self.answer(401, {"problem": {"code": "unauthorized"}})
        return False

    def listed(self):
        """The plugins as the Host lists them: the declarations of its data/yuki.toml, and no folder."""
        settings = self.server.deployment / "data/yuki.toml"
        for plugin in tomllib.loads(settings.read_text(encoding="utf-8")).get("plugins", []):
            self.server.plugins.setdefault(plugin["id"], {
                "plugin_id": plugin["id"], "status": "discovered", "enabled": False, "revision": 1,
                "requested_permissions": plugin.get("grants", []), "approved_permissions": []})
        return self.server.plugins

    def act(self, name, action, body):
        """As the core: another approval leaves a plugin off, and one that is not approved is not switched on."""
        row = self.listed()[name]
        assert body["expected_revision"] == row["revision"]
        if action == "approve":
            assert set(body["permissions"]) <= set(row["requested_permissions"])
            row.update(approved_permissions=body["permissions"], enabled=False, status="disabled")
        else:
            assert action in ("enable", "disable") and row["status"] != "discovered"
            row.update(enabled=action == "enable", status="running" if action == "enable" else "disabled")
        row["revision"] += 1

    def do_GET(self):
        state = self.server
        if self.path == "/healthz":
            return self.answer(200, state.health)
        if not self.allowed():
            return None
        if self.path.startswith("/admin/v1/operations/"):
            kept = state.receipts.get(self.path.rsplit("/", 1)[1])
            if kept is None:
                return self.answer(404, {"problem": {"code": "not_found"}})
            return self.answer(200, {"data": {"expected_revision": kept[0].get("expected_revision")}})
        if self.path.startswith("/admin/v1/plugins"):
            rows = self.listed()
            name = self.path.removeprefix("/admin/v1/plugins").strip("/")
            if name and name not in rows:
                return self.answer(404, {"problem": {"code": "not_found"}})
            return self.answer(200, {"data": rows[name] if name else list(rows.values())})
        assert self.path == "/admin/v1/persons/" + self.person
        return self.answer(200, {"data": {"id": self.person, "revision": state.revision}})

    def do_POST(self):
        state = self.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if not self.allowed():
            return None
        path = self.path.removeprefix("/admin/v1/")
        first, result = state.receipts.get(body["request_id"], (body, None))
        if first != body:
            return self.answer(409, {"problem": {"code": "request_conflict"}})
        if result is None:
            state.effects.append(path)
            state.revision += 1
            parts = path.split("/")
            if parts[0] == "plugins" and parts[1] != "yuki":
                self.act(parts[1], parts[3], body)
            result = {"success": True, "resource_id": self.person, "revision": state.revision}
            if path.endswith("/client-pair"):
                result = {"code_id": "one", "code": "PAIR-ONCE", "purpose": body["purpose"], "replay": False}
            state.receipts[body["request_id"]] = (body, {**result, "code": None, "replay": True}
                                                 if "code" in result else result)
        if state.lose and path.endswith(state.lose):
            state.lose = None
            self.close_connection = True
            return None
        return self.answer(200, {"data": result})


@contextlib.contextmanager
def bot(token="fixture-secret-operator-credential-000000"):
    with ThreadingHTTPServer(("127.0.0.1", 0), Bot) as server:
        server.token, server.receipts, server.effects, server.revision, server.lose = token, {}, [], 0, None
        server.plugins, server.deployment = {}, None
        server.health = {"status": "ok", "database": "ok", "version": "4.2.1"}
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield server, f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()


def pairing_scene(work, setup, tree):
    # install.sh derives the step ids from one recorded request id, in this way.
    owner = uuid.UUID("0f0e0d0c-0b0a-4908-8706-050403020100")
    body = {"display_name": "主人", **{key: str(uuid.UUID(bytes=uuid.uuid5(owner, key).bytes, version=4)) for key in (
        "person_request_id", "superuser_request_id", "pair_request_id")}}
    expected = ["persons", f"persons/{Bot.person}/superuser/grant", f"persons/{Bot.person}/client-pair"]
    results = {}
    for lost in (None, "persons", "grant", "client-pair"):
        with bot() as (server, url):
            env = {"ADMIN_API_URL": url, "YUKI_CONTROL_OPERATOR_TOKEN": server.token}
            server.lose = lost
            if lost:
                assert "unconfirmed" in setup("desktop-pair", "--deployment-root", work, body=body, env=env, code=1).stderr
            result = json.loads(setup("desktop-pair", "--deployment-root", work, body=body, env=env).stdout)
            # A code is shown once. When the reply that held it was lost, the rerun asks for another one.
            again = expected[-1:] if lost == "client-pair" else []
            assert result["person_id"] == Bot.person and server.effects == expected + again
            assert result["code"] == "PAIR-ONCE"
            results[lost or "complete"] = result
    with bot() as (server, url):
        env = {"ADMIN_API_URL": url, "YUKI_CONTROL_OPERATOR_TOKEN": "fixture-secret-wrong-credential-00000000"}
        assert "401" in setup("desktop-pair", "--deployment-root", work, body=body, env=env, code=1).stderr
        setup("desktop-pair", "--deployment-root", work, body={**body, "pair_request_id": "x"}, env=env, code=1)
        assert not server.effects
    return results


def verify_scene(work, setup, tree):
    presets = json.loads(setup("provider-presets", "--json").stdout)
    rows = [line.split("\t") for line in setup("provider-presets").stdout.splitlines()]
    assert rows == [[p["display_name"], p["protocol"], p["default_base_url"]] for p in presets] and len(rows) == 25
    with bot() as (server, url):
        asked = ("--timeout", "3", "--health-url", url + "/healthz")
        # Upstream: _load_current_configuration (deployment_setup/command.py:949). A Bot that is well is not enough.
        bare = setup("verify", "--deployment-root", work, *asked, code=1)
        assert "尚未生成 .env" in bare.stderr and not bare.stdout
        place = work / "verified"
        (place / "webui-config").mkdir(parents=True)
        (place / ".env").write_text("MODEL_PROFILES_FILE=webui-config/model_profiles.toml\n", encoding="utf-8")
        args = ("--deployment-root", place, *asked)
        assert "无法读取 webui-config/model_profiles.toml" in setup("verify", *args, code=1).stderr
        (place / "webui-config/model_profiles.toml").write_text("schema_version = 2\n", encoding="utf-8")
        assert "4.2.1" in setup("verify", *args).stdout
        for wrong in ({"status": "degraded"}, {"version": "4.2.0"}, {"database": "unavailable"}):
            healthy, server.health = server.health, {**server.health, **wrong}
            setup("verify", *args, code=1)
            server.health = healthy
        del server.health["version"]  # The Rust Host names no version yet, so its release cannot be confirmed.
        assert "version" in setup("verify", *args, code=1).stderr
    before = tree(work)
    refused = {"snowluma": setup("snowluma", "--deployment-root", work, code=1).stderr.strip()}
    assert "snowluma" in refused["snowluma"]
    # As upstream answers for a directory that holds no deployment.
    refused["configure"] = setup("configure", "--deployment-root", work, code=1).stdout.splitlines()[-1]
    assert refused["configure"] == "× 部署目录不是完整的 Yuki Release 部署包"
    assert setup("--deployment-root", work, code=1).stdout.splitlines()[-1] == refused["configure"]
    refused["validate"] = setup("validate", "--deployment-root", work, code=1).stderr.strip()
    assert "尚未生成 .env" in refused["validate"]
    assert "没有待应用的插件配置" in setup("apply-pending", "--deployment-root", work).stdout
    assert tree(work) == before
    return {"presets": len(rows), "refused": refused}


WIZARD_CORE = """#!/bin/sh
cat > /dev/null
[ "$1" = check-model ] && { echo asked >> "$CALLS"; echo '{"answered":true,"total_tokens":7,"error":null}'; exit; }
[ "$3" = check-install ] && echo '{"ok":true}'
"""
# What is typed, line by line, each after the question that has this in it. Upstream's test answers the same way in
# test_new_setup_writes_platform_credentials_to_the_platform_document.
DECLARED = """[[plugins]]
id = "monitor"
namespace = "mine.monitor"
program = "/app/data/plugins/monitor"
grants = ["web.read"]
"""
TYPED = (("请选择 [", "openai_compatible"), ("主模型 Base URL", "https://api.example.com/v1"),
         ("主模型 API Key", "fixture-secret-model"), ("主模型名称", "test-model"), ("启用辅助任务模型", "n"),
         ("单独配置 Embedding", "n"), ("请选择 [", "disabled"), ("单独配置 Vision", "n"), ("启用 Plugin 系统", "y"),
         ("请选择 [", "enable"), ("启用 Automation", "n"), ("SnowLuma QQ Gateway", "n"), ("启用 Telegram Bot", "y"),
         ("Telegram Bot Token", "fixture-secret-telegram"), ("请选择 [", "lark"), ("Lark App ID", "cli_lark_setup"),
         ("Lark App Secret", "fixture-secret-lark"), ("启用 QQ 官方 Bot", "y"), ("QQ 官方 Bot AppID", "102000002"),
         ("QQ 官方 Bot AppSecret", "fixture-secret-official"), ("沙箱环境", "y"), ("确认写入以上配置", "y"))


def typed(command, env, answers, piped=None):
    """Run a command on a terminal of its own and type each answer when its question is there. `piped` is its
    standard input instead, while it keeps the terminal."""
    import pty

    source, sink = os.pipe()
    child, terminal = pty.fork()
    if not child:
        try:
            if piped is not None:
                os.dup2(source, 0)
            os.execve(command[0], command, env)
        finally:
            os._exit(127)
    os.close(source)
    os.write(sink, (piped or "").encode())
    os.close(sink)
    seen, at, done = b"", 0, None

    def read(wanted):
        nonlocal seen, at
        while wanted is None or (found := seen.find(wanted.encode(), at)) < 0:
            assert select.select([terminal], [], [], 30)[0], (wanted, seen[-400:].decode(errors="replace"))
            try:
                more = os.read(terminal, 4096)
            except OSError:  # Linux says so when the other side is closed.
                more = b""
            if not more:
                assert wanted is None, (wanted, seen[-400:].decode(errors="replace"))
                return
            seen += more
        at = found + len(wanted.encode())

    try:
        for question, answer in answers:
            read(question)
            os.write(terminal, answer.encode() + (b"" if answer == "\x03" else b"\n"))
        read(None)
        done = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
    finally:
        if done is None:
            os.kill(child, signal.SIGKILL)
            os.waitpid(child, 0)
        os.close(terminal)
    return done, seen.decode()


def wizard_scene(work, setup, tree):
    if os.name == "nt":
        return {"status": "not_run", "reason": "The guided setup runs on the terminal of the Linux image"}
    core, calls = work / "wizard-core.sh", work / "wizard-calls"
    core.write_text(WIZARD_CORE, encoding="utf-8")
    core.chmod(0o700)
    env = {"PATH": os.environ["PATH"], "TERM": "dumb", "YUKI_CORE_BIN": str(core), "CALLS": str(calls)}

    def bundle(name, declared=True):
        place = work / name
        (place / "config").mkdir(parents=True)
        (place / "plugins/monitor").mkdir(parents=True)
        (place / ".env.example").write_text("# note\nCOMPOSE_PROFILES=external\nLLM_MODEL=replace-with-model-name\n"
                                            "UNKNOWN=kept\n", encoding="utf-8")
        (place / "config/SOUL.md").write_text("persona\n", encoding="utf-8")
        (place / "plugins/monitor/plugin.toml").write_text(
            'id = "monitor"\nname = "Monitor"\nversion = "1.0.0"\ndescription = "d"\nentrypoint = "m:P"\n'
            'plugin_api = "10.0"\nyuki_requires = ">=4.0.0,<5.0"\npermissions = ["web.read"]\n', encoding="utf-8")
        if declared:  # The Host runs, and lists, what its settings declare; the folder gives a name and a version.
            (place / "data").mkdir()
            (place / "data/yuki.toml").write_text(DECLARED, encoding="utf-8")
        return place, [str(setup.binary), "--deployment-root", str(place)]

    # Ctrl-C while a secret is typed: the terminal gets its mode back, and nothing is written.
    place, command = bundle("wizard-left")
    before = tree(place)
    code, seen = typed(command, env, [*TYPED[:2], ("主模型 API Key", "\x03")])
    assert code == 2 and "用户退出，未写入任何配置" in seen and tree(place) == before

    place, command = bundle("wizard")
    before = tree(place)
    code, seen = typed(command, env, [*TYPED, ("现在向主模型发送一次纯文字请求", "n")])
    assert code == 0, seen[-600:]
    assert "fixture-secret" not in seen and not calls.exists()
    saved = tree(place)
    assert set(saved) - set(before) == {
        ".env", "character/SOUL.md", "data/platforms.toml", "data/platforms.secrets.json",
        "data/setup/pending.json", "webui-config/model_profiles.toml", "config/control-operators.toml"}
    assert saved["data/yuki.toml"].decode() == DECLARED
    text = saved[".env"].decode()
    assert "LLM_API_KEY=fixture-secret-model\n" in text and "UNKNOWN=kept\n" in text
    assert text.count("fixture-secret") == 1
    assert tomllib.loads(saved["data/platforms.toml"].decode()) == {
        "telegram": {"enabled": True}, "lark": {"enabled": True, "app_id": "cli_lark_setup"},
        "qq_official": {"enabled": True, "app_id": "102000002", "sandbox": True}}
    assert set(json.loads(saved["data/platforms.secrets.json"])["keys"].values()) == {
        "fixture-secret-telegram", "fixture-secret-lark", "fixture-secret-official"}
    assert (place / "data/platforms.secrets.json").stat().st_mode & 0o777 == 0o600
    token = re.search(r"^YUKI_CONTROL_OPERATOR_TOKEN=(\S+)$", text, re.MULTILINE)[1]
    assert len(token) >= 32 and token not in seen
    setup("validate", "--deployment-root", place, env={"YUKI_CORE_BIN": str(core), "CALLS": str(calls)})
    assert tree(place) == saved

    # Whatever is on this machine's PATH: here the Host runs, so its management interface is asked.
    running = work / "running-core.sh"
    running.write_text("#!/bin/sh\ncat > /dev/null\necho '{\"running\":true}'\n", encoding="utf-8")
    running.chmod(0o700)

    # A plugin that asks for more than was shown is not approved, and the choice stays to be made again.
    more = work / "wizard-more"
    shutil.copytree(place, more)
    (more / "data/yuki.toml").write_text(DECLARED.replace('"web.read"', '"web.read", "web.search"'), encoding="utf-8")
    with bot() as (server, url):
        server.token, server.deployment = token, more
        named = {"YUKI_CORE_BIN": str(running), "ADMIN_API_URL": url, "YUKI_CONTROL_CREDENTIAL": token}
        refused = setup("apply-pending", "--deployment-root", more, env=named, code=1).stderr
        assert "重新批准" in refused and server.effects == ["plugins/yuki/actions/discover"]
    assert (more / "data/setup/pending.json").exists()

    # A stopped Host is not asked: yuki-core has its data and gets what was shown. A running one is, as below.
    still, log = work / "wizard-still", work / "decided.json"
    shutil.copytree(place, still)
    offline = work / "offline-core.sh"
    offline.write_text('#!/bin/sh\n[ "$*" = "--data data apply-plugins" ] || exit 9\ncat > "$DECIDED"\necho "$ANSWER"\n',
                       encoding="utf-8")
    offline.chmod(0o700)
    named = {"YUKI_CORE_BIN": str(offline), "DECIDED": str(log)}
    refused = setup("apply-pending", "--deployment-root", still, env={**named, "ANSWER": '{"running":true}'}, code=1)
    assert "YUKI_CONTROL_CREDENTIAL" in refused.stderr and (still / "data/setup/pending.json").exists()
    done = setup("apply-pending", "--deployment-root", still, env={**named, "ANSWER": '{"changed":1}'}).stdout
    assert "已应用 1 个插件" in done and not (still / "data/setup/pending.json").exists()
    assert json.loads(log.read_text(encoding="utf-8"))["plugins"] == {"monitor": {
        "enabled": True, "permissions": ["web.read"], "declaration": tomllib.loads(DECLARED)["plugins"][0]}}

    # A folder that no setting declares is never in the Host's list, so the setup does not offer it.
    place_alone, command = bundle("wizard-undeclared", declared=False)
    before_alone = tree(place_alone)
    unasked = "".join(answer + "\n" for _, answer in TYPED if answer != "enable")
    alone = subprocess.run(command, input=unasked, text=True, encoding="utf-8", capture_output=True, env=env,
                           timeout=60, start_new_session=True)
    assert alone.returncode == 0 and "Host 不会列出 plugins/monitor" in alone.stdout, alone.stdout[-600:]
    made = set(tree(place_alone)) - set(before_alone)
    assert "data/yuki.toml" in made and "data/setup/pending.json" not in made

    # The chosen plugin is switched on by the running Host, and the choice is then done with.
    with bot() as (server, url):
        server.token, server.deployment = token, place
        named = {"YUKI_CORE_BIN": str(running), "ADMIN_API_URL": url, "YUKI_CONTROL_CREDENTIAL": token}
        # As upstream's client: the operator's own token of .env is not taken for it.
        refused = setup("apply-pending", "--deployment-root", place, code=1,
                        env={"YUKI_CORE_BIN": str(running), "ADMIN_API_URL": url}).stderr
        assert "YUKI_CONTROL_CREDENTIAL" in refused and not server.effects
        done = setup("apply-pending", "--deployment-root", place, env=named).stdout
        assert "已应用 1 个插件" in done and token not in done
        assert server.effects == ["plugins/yuki/actions/discover", "plugins/monitor/actions/approve",
                                  "plugins/monitor/actions/enable"]
        monitor = server.plugins["monitor"]
        assert monitor["enabled"] and monitor["approved_permissions"] == ["web.read"]
    assert not (place / "data/setup/pending.json").exists() and (place / "data/setup/restart-required").exists()

    # Without a terminal the answers come from standard input, the same ones. The end of the input is no yes to a
    # request that costs money.
    place, command = bundle("wizard-piped")
    answers = "".join(answer + "\n" for _, answer in TYPED)
    piped = subprocess.run(command, input=answers, text=True, encoding="utf-8", capture_output=True, env=env,
                           timeout=60, start_new_session=True)
    assert piped.returncode == 0, piped.stdout[-600:]
    assert "fixture-secret" not in piped.stdout + piped.stderr and not calls.exists()
    assert tree(place)["data/platforms.secrets.json"] == saved["data/platforms.secrets.json"]
    # The same with a terminal there: a key is not asked on it, which would leave the piped one to the next question.
    place, command = bundle("wizard-piped-on-a-terminal")
    code, seen = typed(command, env, [], answers)
    assert code == 0 and "fixture-secret" not in seen and not calls.exists()
    text = tree(place)[".env"].decode()
    assert "LLM_MODEL=test-model\n" in text and "LLM_API_KEY=fixture-secret-model\n" in text
    # A key that is pasted with a second line: the rest is no answer to the next question, and is not shown.
    place, command = bundle("wizard-asked")
    pasted = [(question, answer + "\nfixture-secret-rest" if "主模型 API Key" in question else answer)
              for question, answer in TYPED]
    code, seen = typed(command, env, [*pasted, ("现在向主模型发送一次纯文字请求", "y")])
    assert code == 0 and "本次总用量（token）：7" in seen and "fixture-secret" not in seen
    assert "fixture-secret-rest" not in tree(place)[".env"].decode()
    assert calls.read_text(encoding="utf-8") == "asked\n"
    changed = change_scene(work, setup, tree, env, bundle)
    return {"written": sorted(set(saved) - set(before)), "requests_without_a_yes": 0, "changed": changed}


def change_scene(work, setup, tree, env, bundle):
    """A deployment that has its .env: one section is changed, then the same change is stopped at several moments."""
    place, command = bundle("wizard-changed")
    first = "".join(answer + "\n" for _, answer in TYPED)
    done = subprocess.run(command, input=first, text=True, encoding="utf-8", capture_output=True, env=env, timeout=60,
                          start_new_session=True)
    assert done.returncode == 0, done.stdout[-600:]
    (place / "data/setup/pending.json").unlink()
    mine = "# mine\nEXTENSION=fixture-secret-extension\nVISION_API_KEY=${LLM_API_KEY}\n"
    with (place / ".env").open("a", encoding="utf-8") as file:
        file.write(mine)
    before = tree(place)
    # Enter alone changes nothing, and so does leaving at the last question.
    code, seen = typed(command, env, [("请选择编号", "")])
    assert code == 2 and "未选择任何配置区块，未写入配置" in seen and tree(place) == before
    native = [("请选择编号", "3"), ("请选择 [", "native")]
    code, seen = typed(command, env, [*native, ("确认写入以上配置", ":quit")])
    assert code == 2 and tree(place) == before

    copy = work / "wizard-stopped"
    shutil.copytree(place, copy)
    code, seen = typed(command, env, [*native, ("确认写入以上配置", "y")])
    assert code == 0 and "fixture-secret" not in seen, seen[-600:]
    after = tree(place)
    backup = re.search(r"原配置已备份到 (\.yuki/backups/\d{8}T\d{6}\.\d{6}Z)", seen)[1]
    models = "webui-config/model_profiles.toml"
    assert set(after) - set(before) == {f"{backup}/.env", f"{backup}/{models}", "data/setup/restart-required"}
    assert after["data/setup/restart-required"] == b"configuration-changed\n"
    for name in (".env", models):
        assert after[f"{backup}/{name}"] == before[name]
        assert (place / backup / name).stat().st_mode & 0o777 == 0o600
    assert {name for name in before if before[name] != after[name]} == {".env", models}
    assert mine in after[".env"].decode() and "WEB_MODE=native\n" in after[".env"].decode()
    assert tomllib.loads(after[models].decode())["search_backend"] == "model"

    # Killed at any moment, it has changed nothing or the next run finishes it. The files never stay apart.
    states = set()
    for number in range(8):
        root = work / f"wizard-stopped-{number}"
        shutil.copytree(copy, root)
        again = [str(setup.binary), "--deployment-root", str(root)]
        child = subprocess.Popen(again, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, start_new_session=True)
        child.stdin.write("3\nnative\ny\n".encode())
        child.stdin.flush()
        shown = b""
        while "确认写入以上配置".encode() not in shown:
            more = os.read(child.stdout.fileno(), 4096)
            assert more, shown.decode(errors="replace")[-600:]
            shown += more
        time.sleep(number * .003)
        child.kill()
        child.communicate(timeout=30)
        done = subprocess.run(again, input="\n", text=True, encoding="utf-8", capture_output=True, env=env, timeout=60,
                              start_new_session=True)
        assert done.returncode == 2, done.stdout[-600:]
        left = tree(root)
        state = tuple("new" if left[name] == after[name] else "old" if left[name] == before[name] else "neither"
                      for name in (".env", models))
        assert state in (("old", "old"), ("new", "new")), state
        assert not any(name.startswith(".yuki/") and "/backups/" not in name for name in left), sorted(left)
        assert not any(".yuki-setup-" in name for name in left), sorted(left)
        states.add(state[0])

    with bot() as (server, url):
        server.health.update(web_configured=True, automation_enabled=False)
        args = ("--deployment-root", place, "--timeout", "3", "--health-url", url + "/healthz")
        listed = setup("verify", *args).stdout.splitlines()
        assert listed == ["Yuki 部署状态", "✓ Yuki 版本：4.2.1", "✓ Bot 状态：ok", "✓ 数据库：ok", "i 已启用功能：Web"], listed
    return {"backup": backup, "stopped": sorted(states)}
