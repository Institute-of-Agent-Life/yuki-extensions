"""Bind a fresh Host to the exact package verified by the EXT-082 producer."""
import json
import os
from pathlib import Path
import secrets
import subprocess
import time
import tomllib
import zipfile

from assembled_backend import SOURCE, check, digest, key, receipt
from hashlib import file_digest
import release_inputs

RELEASE = ("YUKI_EXT_082", "YUKI_EXT_082_ZIP")
CONNECTOR = "packages/yuki-agent-connector"


def install(root, host):
    outputs = Path(os.environ[RELEASE[0]])
    archive = Path(os.environ[RELEASE[1]])
    files = ["polyglot-release-schema.json", "immutable-consumer-witness.json"]
    producer = receipt(outputs, "EXT-082", files)
    schema, witness = (json.loads((outputs / file).read_bytes()) for file in files)
    check(digest(archive) == witness["candidate_sha256"], "not the tested EXT-082 ZIP")
    check((schema["revision"], schema["target"], schema["schema"], schema["apiRevision"],
           schema["connectorVersion"], schema["connectorProtocol"], schema["packagedConnectorProtocol"]) ==
          (SOURCE, "linux/amd64", "0187", 21, "0.10.14", 5, 5), "mixed backend inputs")
    selected = {"web-fetch/yuki-web-fetch", "web-fetch/plugin-read-webpage.toml",
                "web-fetch/plugin-webpage-read.toml"}
    inventory = schema["sha256"]
    wheel, = [name for name in inventory if name.startswith(CONNECTOR + "/") and name.endswith(".whl")]
    selected.add(wheel)
    check(selected <= inventory.keys(), "reader or connector missing")
    with zipfile.ZipFile(archive) as z:
        check(sorted(z.namelist()) == sorted([*inventory, "yuki-release.json"]), "ZIP inventory changed")
        check(json.loads(z.read("yuki-release.json")) == schema, "package metadata mismatch")
        for name, expected in inventory.items():
            check(not Path(name).is_absolute() and ".." not in Path(name).parts, "bad release path")
            with z.open(name) as src:
                check(file_digest(src, "sha256").hexdigest() == expected, "changed release member")
            if name in selected:
                path = host.work / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(z.read(name))
                check(digest(path) == expected, "install digest mismatch")
    worker = host.work / "web-fetch/yuki-web-fetch"
    worker.chmod(0o700)
    connector = release_inputs.verify(root / CONNECTOR, host.work / wheel)
    return dict(package_sha256=witness["candidate_sha256"], inventory_sha256=digest(outputs / files[0]),
                worker_sha256=digest(worker), connector=connector, connector_sha256=inventory[wheel],
                release_snapshot=producer["source_snapshot_sha256"], connector_version=schema["connectorVersion"])


def pair_installed(root, host, token, package):
    """Use the same verified wheel and a fresh CLI data directory. Never return credentials."""
    import language_runner as lr
    unit = root / CONNECTOR
    wheel, = (host.work / CONNECTOR).glob("*.whl")
    check(digest(wheel) == package["connector_sha256"], "installed connector wheel changed")
    place = lr.formal_place("backend-connector", root=root, scope=(CONNECTOR,))
    try:
        python = lr.install_env(unit, place.work / "env", place, place.lock, offline=False)
        place.run(["uv", "pip", "install", "--python", python, "--no-deps", "--no-index", wheel], unit)
        directory = host.work / "paired-connector"
        directory.mkdir()
        address = f"http://127.0.0.1:{host.port}"
        body = dict(request_id=key(), purpose="connector")
        codes = "/client/v1/link-codes"
        issued = host.http(codes, token, body)
        replay = host.http(codes, token, body)
        check(not issued["replay"] and replay["replay"] and replay["code"] is None
              and replay["code_id"] == issued["code_id"], "link code replay issued a second credential")
        cmd = [python, "-I", "-B", "-m", "yuki_agent_connector", "--data-dir", directory, "pair",
               "--url", address, "--label", "isolated connector", "--code-stdin"]
        done = subprocess.run(cmd, cwd=directory, env=dict(PATH=os.defpath, HOME=str(directory), TMPDIR=str(directory)),
                              input=issued["code"] + "\n", capture_output=True, text=True, timeout=30)
        check(done.returncode == 0, "installed Connector CLI failed to pair with candidate Host")
        config = directory / "config.json"
        paired = json.loads(config.read_bytes())
        check(config.stat().st_mode & 0o077 == 0 and not paired["full_access"] and not paired["instances"],
              "connector pairing unexpectedly grants access or exposes its local configuration")
        devices = host.http("/client/v1/computer-access", token)["computers"]
        check(devices == [{"id": paired["device_id"], "label": "isolated connector"}],
              "Host did not register the installed connector")
        host.http("/client/v1/me", paired["token"], want=401, problem="unauthenticated")
        check(digest(wheel) == package["connector_sha256"], "connector wheel changed during pairing")
        result = dict(device_id=paired["device_id"], version=package["connector_version"],
                      wheel_sha256=package["connector_sha256"], pair="installed CLI over loopback",
                      protocol_session="pending", request_id=body["request_id"])
    finally:
        place.reclaim()
    check(not place.escapes(), "connector installation escaped its work directory")
    return result


def declaration(host, *, changed=False):
    name = "webpage_read"
    path = host.work / "web-fetch" / ("plugin-" + name.replace("_", "-") + ".toml")
    data = path.read_text()
    plugin = tomllib.loads(data)
    tool, = plugin["tools"]
    check(plugin["id"] == "web-fetch" and plugin["grants"] == ["tool.call"]
          and tool["name"] == name and plugin["program"] == "yuki-web-fetch", "wrong tool declaration")
    program = host.work / "web-fetch/yuki-web-fetch"
    allowed = plugin["env"]
    check(set(allowed) == {"YUKI_WEB_FETCH_" + x for x in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")},
          "unexpected proxy environment")
    if changed:
        allowed = ["YUKI_WEB_FETCH_HTTP_PROXY", "YUKI_WEB_FETCH_NO_PROXY"]
    tool_body = data.split("[[tools]]", 1)[1]
    return ('\n[[plugins]]\nid="web-fetch"\nnamespace="web-fetch"\nprogram=' + json.dumps(str(program))
            + '\nenv=' + json.dumps(allowed)
            + '\ngrants=["tool.call"]\n[[plugins.tools]]\n' + tool_body)


def operator(host, *, identity=False):
    token = secrets.token_urlsafe(36)
    host.env["YUKI_TEST_OPERATOR"] = token
    capabilities = ["control.plugin.read", "control.plugin.mutate", "control.operation.read"]
    if identity:
        capabilities += ["identity.person." + action for action in ("create", "read", "rename", "disable", "enable")]
        capabilities += [
            "identity.client.pair", "identity.client.revoke", "identity.person.superuser",
            "identity.person.merge", "identity.person.forget",
            "identity.binding.attach", "identity.binding.read", "identity.binding.read_external", "identity.binding.disable",
            "identity.binding.enable", "identity.binding.transfer", "identity.binding.unbind",
            "identity.presence.register", "identity.presence.read", "identity.presence.transfer",
            "identity.presence.set_ingest", "identity.presence.stop", "identity.presence.start",
            "identity.presence.unregister",
        ]
    (host.data / "operators.toml").write_text(
        '[[operators]]\nprincipal_id="' + key() + '"\ntoken_env="YUKI_TEST_OPERATOR"\n'
        'capabilities=' + json.dumps(capabilities) + '\n')
    host.base = 'operator_registry_file="operators.toml"\n' + host.base
    host.config.write_text(host.base)
    return token


def additional_operator(host, variable, capabilities):
    token = secrets.token_urlsafe(36)
    host.env[variable] = token
    with (host.data / "operators.toml").open("a") as registry:
        registry.write('\n[[operators]]\nprincipal_id="' + key() + '"\ntoken_env="' + variable +
                       '"\ncapabilities=' + json.dumps(capabilities) + '\n')
    return token


def lifecycle(root, host):
    package = install(root, host)
    token = operator(host)
    reader = additional_operator(host, "YUKI_TEST_READER", ["control.plugin.read"])
    endpoint = "/admin/v1/plugins/{identity}"
    target = {"identity": "web-fetch"}
    history = []

    def view():
        return host.http(endpoint, token, params=target)

    def action(method, data=None, want=200):
        if data is None:
            data = dict(request_id=key(), expected_revision=0 if method == "discover" else view()["revision"])
        return host.http(endpoint + "/actions/{action}", token, data, params=dict(target, action=method), want=want)

    def expect(status):
        limit = time.monotonic() + 15
        while True:
            state = view()
            if state["status"] == status:
                history.append({"status": status, "permissions": state["approved_permissions"]})
                return state
            check(time.monotonic() < limit, "plugin failed to reach " + status)
            time.sleep(0.15)

    with host.running():
        host.http(endpoint, token, params=target, want=404)
        host.config.write_text(host.base + declaration(host))
        initial = dict(request_id=key(), expected_revision=0)
        action("discover", dict(request_id=key(), expected_revision=1), want=409)
        host.http(endpoint, token, params=target, want=404)
        discover = action("discover", initial)
        check(not expect("discovered")["approved_permissions"], "implicit grant")
        action("enable", want=409)
        doctor = action("doctor")
        check(doctor["effective_state"]["diagnostics"]["problems"] == ["approval_required"],
              "unapproved package lacked a diagnostic")
        decision = dict(request_id=key(), expected_revision=view()["revision"], permissions=["tool.call"])
        for method in ("approve", "enable", "disable", "doctor"):
            denied = dict(request_id=key(), expected_revision=decision["expected_revision"])
            if method == "approve":
                denied["permissions"] = decision["permissions"]
            host.http(endpoint + "/actions/{action}", reader, denied,
                      params=dict(target, action=method), want=403)
        unchanged = host.http(endpoint, reader, params=target)
        check(unchanged["revision"] == decision["expected_revision"] and
              unchanged["status"] == "discovered" and not unchanged["approved_permissions"],
              "read-only operator changed plugin state")
        approval = action("approve", decision)
        action("enable")
        check(expect("running")["approved_permissions"] == ["tool.call"], "wrong effective grant")
        action("disable")
        expect("disabled")
        host.config.write_text(host.base + declaration(host, changed=True))
        action("discover")
        check(not expect("discovered")["approved_permissions"], "changed tool retained approval")
        check(action("discover", initial) == discover, "discovery replay changed")
        host.config.write_text(host.base)
        action("discover")
        expect("unavailable")
        # Remove only the case's isolated installation. Restore from the producer ZIP and
        # retain its original Host data directory across a cold start.
        for name in ("yuki-web-fetch", "plugin-read-webpage.toml", "plugin-webpage-read.toml"):
            (host.work / "web-fetch" / name).unlink()
        check(install(root, host) == package, "reinstalled package does not match producer")
        host.config.write_text(host.base + declaration(host))
        action("discover")
        check(not expect("discovered")["approved_permissions"], "reinstallation revived approval")
    with host.running():
        check(not expect("discovered")["approved_permissions"], "cold start revived approval")
        check(action("approve", decision) == approval, "old approval receipt unavailable")
        check(not view()["approved_permissions"], "old approval affected the new installation")
        action("enable", want=409)
        action("approve", dict(request_id=key(), expected_revision=view()["revision"], permissions=["tool.call"]))
        action("enable")
        check(expect("running")["approved_permissions"] == ["tool.call"], "reinstalled worker not approved")
        action("disable")
        expect("disabled")
    check(digest(host.work / "web-fetch/yuki-web-fetch") == package["worker_sha256"], "changed installed plugin")
    return dict(package=package, lifecycle=history, pending=[
        "Python workflow and API plugin", "Rust hygiene plugin", "pending forget and original effects"])
