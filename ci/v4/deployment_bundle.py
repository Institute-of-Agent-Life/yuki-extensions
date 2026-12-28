"""Build and consume both candidate deployment formats from the pinned release allowlist."""
import ast
import json
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tomllib
import zipfile

from release_source import COMMIT, VERSION, verify


def file_hashes(folder):
    return {p.relative_to(folder).as_posix(): sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob("*")) if p.is_file()}


def check_templates(folder):
    routes = {}
    for file in ("model_profiles.example.toml", "model_profiles.providers.example.toml"):
        spec = tomllib.loads((folder / "config" / file).read_text())
        if spec["schema_version"] != 3 or not {"chat_agent", "plugin_agent_session", "memory_dream",
                                               "memory_self_reflection"} <= spec["routes"].keys():
            raise ValueError("missing model route")
        for target in spec["routes"].values():
            profile = spec["profiles"][target]
            if not profile["provider"] or not profile["protocol"] or not profile["api_key_env"]:
                raise ValueError("invalid profile")
        if spec.get("search_backend", "model") != "model":
            raise ValueError("retired search service")
        if "search_connection" in spec:
            search = spec["profiles"][spec["search_connection"]]
            if "native_web_search" not in search["capabilities"]:
                raise ValueError("missing native search capability")
        routes[file] = spec["routes"]
    return routes


def value(path, key):
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == key:
            return ast.literal_eval(node.value)
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == key for t in node.targets):
            return ast.literal_eval(node.value)
    raise ValueError("unresolved metadata: " + key)


def schema(root):
    revisions = {}
    for path in (root / "migrations/versions").glob("*.py"):
        revision, previous = value(path, "revision"), value(path, "down_revision")
        if revision in revisions or not path.name.startswith(revision + "_"):
            raise ValueError("ambiguous release migration")
        revisions[revision] = previous
    head, = revisions.keys() - set(revisions.values())
    node = head
    while node is not None:
        node = revisions.pop(node)
    if revisions or head != "0187":
        raise ValueError("invalid schema lineage")
    return head


def release_files(installed, destination, metadata):
    for name in ("install.sh", "install.ps1", "docker-compose.yml", "Yuki-" + VERSION + "-Upgrade.md", ".env.example"):
        target = "default.env.example" if name == ".env.example" else name
        (destination / target).write_bytes((installed / name).read_bytes())
    (destination / "install.sh").chmod(0o755)
    hashes = file_hashes(destination)
    manifest = destination / "yuki-release.json"
    manifest.write_text(json.dumps({**metadata, "sha256": hashes}, indent=2, sort_keys=True) + "\n")
    sums = file_hashes(destination)
    (destination / "SHA256SUMS").write_text("".join(f"{digest}  {file}\n" for file, digest in sums.items()))


def verify_release(destination, metadata):
    actual = file_hashes(destination)
    del actual["SHA256SUMS"]
    if (destination / "SHA256SUMS").read_text().splitlines() != [f"{digest}  {name}" for name, digest in actual.items()]:
        raise ValueError("invalid deployment checksums")
    del actual["yuki-release.json"]
    if json.loads((destination / "yuki-release.json").read_bytes()) != {**metadata, "sha256": actual}:
        raise ValueError("deployment metadata drift")


def platforms(installation):
    observed = {}
    for file, calls in (("install.sh", ('pull "$image"', 'pull "$environment_image"')),
                        ("install.ps1", ("Pull-Image $Image", "Pull-Image $Environment"))):
        script = (installation / file).read_text()
        for name in ("linux/amd64", "linux/arm64", "x86_64", "aarch64"):
            assert name in script
        assert "docker pull --quiet --platform" in script
        order = [script.index(key) for key in (*calls, "setup platforms-migrate", "docker compose up",
                                                "/livez", "setup environment-check")]
        assert order == sorted(order)
        observed[file] = dict(order=order, check="source order only")
    return observed


def deployment(source, destination, work, connector):
    files = {p.relative_to(source).as_posix(): p.read_bytes() for p in source.rglob("*") if p.is_file()}
    verify(files)
    sys.path.insert(0, str(source))
    try:
        from scripts import build_release_bundle as upstream
    finally:
        sys.path.pop(0)
    assert Path(upstream.__file__).resolve() == source / "scripts/build_release_bundle.py"
    assert upstream.project_version(source) == VERSION
    top = work / ("yuki-" + VERSION + "-deploy")
    selected = upstream.select_bundle_files(files, VERSION)
    extra = "config/model_profiles.providers.example.toml"
    selected[extra] = extra
    for src, target in selected.items():
        path = top / target
        path.parent.mkdir(parents=True, exist_ok=True)
        data = files[src]
        if target in (".env.example", extra):
            data = b"".join(line for line in data.splitlines(keepends=True) if b"tavily" not in line.lower())
        path.write_bytes(data)
    for name in upstream._EMPTY_DIRECTORIES:
        (top / name).mkdir(exist_ok=True)
    destination.mkdir()
    archive = destination / (top.name + ".zip")
    tgz = destination / (top.name + ".tar.gz")
    upstream._write_zip(top, archive, 0)
    upstream._write_tar_gz(top, tgz, 0)
    installed = work / "unzipped" / top.name
    with zipfile.ZipFile(archive) as pack:
        pack.extractall(installed.parent)
    with tarfile.open(tgz) as pack:
        pack.extractall(work / "untarred", filter="data")
    assert file_hashes(installed) == file_hashes(work / "untarred" / top.name) == file_hashes(top)
    for script in ("install.sh", "deploy/snowluma.sh"):
        subprocess.run(["sh", "-n", script], cwd=installed, check=True)
        result = subprocess.run(["sh", script, "--help"], cwd=installed, check=True,
                                capture_output=True, text=True)
        assert "Usage:" in result.stdout + result.stderr
    local = (installed / "docker-compose.local.yml").read_text()
    assert 'ports: !override' in local and 'volumes: !override' in local
    assert "127.0.0.1:${YUKI_LOCAL_PORT:-8080}:8080" in local
    mounts = [line.strip()[2:] for line in local.split("volumes: !override")[1].split("  manager:")[0].splitlines()
              if line.strip().startswith("- ")]
    assert {"./config:/app/config:ro", "./plugins:/app/plugins:ro", "./data:/app/data"} <= set(mounts)
    assert all((installed / name.split(":")[0]).is_dir() for name in mounts if name.startswith("./"))
    env = (installed / ".env.example").read_text()
    assert "tavily" not in env.lower() and "WEB_SEARCH_BACKEND=model" in env
    plugin = tomllib.loads((installed / "plugins/subscription-monitor/plugin.toml").read_text())
    assert plugin["plugin_api"] == value(source / "src/yuki_plugin_sdk/api.py", "PLUGIN_API_VERSION") == "10.0"
    assert "network.http.unrestricted" in plugin["permissions"]
    agents = source / "src/yuki/external_agents/service.py"
    metadata = dict(version=VERSION, revision=COMMIT, pluginApi=plugin["plugin_api"],
                    apiRevision=value(source / "src/yuki/client_api/version.py", "CLIENT_API_REVISION"),
                    minConnectorProtocol=value(agents, "MIN_CONNECTOR_PROTOCOL"),
                    connectorProtocol=value(agents, "CONNECTOR_PROTOCOL"))
    assert (metadata["apiRevision"], metadata["minConnectorProtocol"], metadata["connectorProtocol"]) == (21, 5, 5)
    metadata.update(schema=schema(source), connectorVersion=value(connector, "__version__"),
                    packagedConnectorProtocol=value(connector, "PROTOCOL_VERSION"))
    assert metadata["connectorVersion"] == "0.10.14" and metadata["packagedConnectorProtocol"] == 5
    release_files(installed, destination, metadata)
    verify_release(destination, metadata)
    base = (installed / "docker-compose.yml").read_text()
    assert 'profiles: ["snowluma"]' in base and "./webui-config:/app/webui-config" in base
    return dict(metadata=metadata, installer_platforms=platforms(installed), installed=file_hashes(installed), mounts=mounts, routes=check_templates(installed),
                plugin_permissions=plugin["permissions"], script_help=True,
                live_compose=False, gateway="not started")
