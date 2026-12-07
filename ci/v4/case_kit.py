"""What the v4.1 cases share: the checks a run records, the build slot it inherited, a tracked file's bytes in a
sparse checkout, and evidence written without host paths."""

import contextlib
import hashlib
import json
import os
import subprocess
from pathlib import Path


class Checks:
    """Every check, in order. A failed check is recorded and the run goes on; failures() names them."""

    def __init__(self):
        self.rows = []

    def check(self, name, ok, k00=None, detail=None, observed=None):
        """observed is what the check saw, recorded whether it passed or not; detail only when it failed."""
        row = {"name": name, "passed": bool(ok), **({"k00": k00} if k00 else {}),
               **({"observed": observed} if observed is not None else {})}
        if not ok and detail is not None:
            row["detail"] = str(detail)[:2000]
        self.rows.append(row)
        return bool(ok)

    def equal(self, name, actual, expected, k00=None):
        return self.check(name, actual == expected, k00, f"{actual!r} != {expected!r}")

    @contextlib.contextmanager
    def judged(self, name, k00=None):
        """A check that fails, rather than stops the run, when what it needs cannot be had."""
        try:
            yield
        except Exception as error:  # the check names what could not be judged and why
            self.check(name + " (could not be judged)", False, k00, f"{type(error).__name__}: {error}")

    def failures(self):
        return [row["name"] for row in self.rows if not row["passed"]]


_TOOLS = []


def core():
    """yuki-core's K16 tools for this process, loaded once: core_tools.load() refuses to load them twice."""
    if not _TOOLS:
        import core_tools
        _TOOLS.append(core_tools.load())
    return _TOOLS[0]


def held_slot(root, card, env=None):
    """The host's build slot this run inherited, verified before its first build command through yuki-core's K16
    tools at the commit ci/v4/core-tools.lock.json pins: the token in YUKI_V4_LEASE, of env or else this process's,
    must be the live generation's. Raises RuntimeError, saying so, for a run that has no token or one that holds no
    slot."""
    refusal = (f"{card} runs only in the host's K16 build slot: start it through the slot's holder (devrun on the "
               "Mac, or yuki-core's ci/check.py or ci/windows.py), which passes its lease in YUKI_V4_LEASE")
    token = (os.environ if env is None else env).get("YUKI_V4_LEASE")
    if not token:
        raise RuntimeError(refusal + "; this run has none")
    tools = core()
    budget = tools.budget
    cfg = budget.host(budget.load_roots(), None, tools.workspace)
    try:
        holder = budget.held_by(cfg["lock"], token, budget.load_policy())
    except budget.Busy as error:
        raise RuntimeError(f"{refusal}; the token this run has holds no build slot: {error}") from None
    return {"slot": "inherited", "host": cfg["name"], "holder": holder.get("owner"),
            "core_tools": tools.lock["commit"]}


def blob(root, path):
    """A tracked file's bytes: from the working tree, else from HEAD when a sparse checkout left it out."""
    file = root / path
    if file.is_file():
        return file.read_bytes()
    found = subprocess.run(["git", "-C", str(root), "cat-file", "blob", "HEAD:" + path], capture_output=True)
    if found.returncode:
        raise FileNotFoundError(f"{path} is neither in the working tree nor at HEAD")
    return found.stdout


def public_run_id(token):
    """The name evidence gives a run in place of its K16 lease token, the slot's credential: one-way, and the same
    for every file of the run."""
    return "lease-" + hashlib.sha256(token.encode()).hexdigest()[:12]


def lease_places(env=None):
    """(token, public run ID) for the lease this process holds, first in any replacement: hjw names a run's folder
    by its token, so a path can carry it."""
    token = (os.environ if env is None else env).get("YUKI_V4_LEASE")
    return [(token, public_run_id(token))] if token else []


def public(value, places):
    """value with every host path this run knows written as its placeholder: evidence names no host path."""
    if isinstance(value, str):
        for path, name in places:
            value = value.replace(path, name)
        return value
    if isinstance(value, dict):
        return {public(k, places): public(v, places) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [public(v, places) for v in value]
    return value


def write(output, name, value, places):
    """value as evidence: the lease token first written as the run's public ID, then every host path as its
    placeholder."""
    text = json.dumps(public(value, [*lease_places(), *places]), indent=2, ensure_ascii=False)
    (Path(output) / name).write_bytes((text + "\n").encode())
