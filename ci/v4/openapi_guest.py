import os, sys, hashlib, subprocess, json
from pathlib import Path
import io, tarfile

if not __debug__:
    raise RuntimeError("input verification requires assertions")
root = Path.cwd()
out = Path("/tmp/yuki/out")
rec = Path("input.json").read_bytes()
assert hashlib.sha256(rec).hexdigest() == sys.argv[1]
for n, h in json.loads(rec)["files"].items():
    assert hashlib.sha256(Path(n).read_bytes()).hexdigest() == h, n
(out / "source-record.json").write_bytes(rec)
os.environ.update(YUKI_V4_HOST="win", YUKI_CORE_TOOLS_DIR=str(root / "core"))
sys.path.insert(0, str(root / "core/ci/v4"))


def digest(b):
    return hashlib.sha256(b).hexdigest()


def get(urls, sha):
    for url in urls:
        r = subprocess.run(["curl", "-fsSL", "--max-time", "75", url], stdout=subprocess.PIPE)
        if r.returncode == 0 and digest(r.stdout) == sha:
            return r.stdout
    raise RuntimeError("No verified tool archive")


prefix = Path("/tmp/yuki/bin")
prefix.mkdir()
node = "node-v22.17.1-linux-x64"
b = get(
    [
        u + "v22.17.1/" + node + ".tar.xz"
        for u in ["https://nodejs.org/dist/", "https://npmmirror.com/mirrors/node/"]
    ],
    "ff04bc7c3ed7699ceb708dbaaf3580d899ff8bf67f17114f979e83aa74fc5a49",
)
with tarfile.open(fileobj=io.BytesIO(b), mode="r:xz") as t:
    t.extractall(prefix, filter="data")
for n in ["node", "npm"]:
    print(n, digest((prefix / node / "bin" / n).read_bytes()), flush=True)
os.environ["PATH"] = str(prefix) + ":" + str(prefix / node / "bin") + ":" + os.environ["PATH"]

import budget

policy = budget.load_policy()
cfg = budget.host(budget.load_roots())
with budget.Lease(cfg["lock"], "win:EXT-078", policy, cfg) as lease:
    os.environ.update(budget.controlled_env(policy, cfg["controlled_root"], cfg["env_root"]))
    os.environ.update(
        **budget.toolchain_env(cfg),
        YUKI_V4_LEASE=lease.token,
        YUKI_SOURCE_SNAPSHOT_SHA256=sys.argv[1],
        CARGO_INCREMENTAL="0",
    )

    def run():
        os.environ.update(
            npm_config_registry="https://registry.npmmirror.com",
            npm_config_fetch_retries="1",
            npm_config_fetch_timeout="35000",
        )
        import tomllib

        requirements = []
        for p in tomllib.loads(Path("input/uv.lock").read_text())["package"]:
            if (
                not p.get("wheels")
                or p["name"].startswith(("pyobjc", "types-", "pytest", "mypy"))
                or p["name"] in "ruff grimp import-linter win32-setctime librt".split()
            ):
                continue
            requirements.append(
                p["name"] + "==" + p["version"] + " " + " ".join("--hash=" + w["hash"] for w in p["wheels"])
            )
        Path("requirements.txt").write_text("\n".join(requirements))
        with subprocess.Popen(
            ["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund", "--prefer-offline"],
            cwd="input/desktop",
        ) as npm:
            for mirror in ["https://pypi.tuna.tsinghua.edu.cn/simple", "https://pypi.org/simple"]:
                if not subprocess.call(
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "pip",
                        "install",
                        "--quiet",
                        "--no-cache-dir",
                        "--disable-pip-version-check",
                        "--no-deps",
                        "--no-compile",
                        "--require-hashes",
                        "--only-binary=:all:",
                        "--target",
                        "deps",
                        "--index-url",
                        mirror,
                        "-r",
                        "requirements.txt",
                    ]
                ):
                    break
            else:
                raise RuntimeError("locked wheels unavailable")
            if npm.wait():
                raise RuntimeError("npm ci failed")
        os.environ.update(
            PYTHONPATH=str(root / "deps"), YUKI_OPENAPI_INPUT=str(root / "input"), PYTHONDONTWRITEBYTECODE="1"
        )
        subprocess.run(
            [sys.executable, "-B", "ci/check.py", "EXT-078", "--out", str(out / "EXT-078")],
            cwd="ext",
            check=True,
        )

    def save(record):
        (out / "k16-stage.json").write_text(json.dumps(record))

    result = budget.stage(
        "win:EXT-078",
        run,
        lambda: budget.observe_host(cfg),
        policy,
        lease=lease,
        reclaim=lease.reclaim,
        save=save,
        switch=lease.reclaim_inactive,
        cleanup=lambda: budget.empty(cfg["env_root"] / policy["controlled_env"]["TMPDIR"]),
    )
    print(result["status"], result["problems"])
    if result["status"] != "pass":
        sys.exit(1)
