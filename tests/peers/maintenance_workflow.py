"""Crash and ownership scenarios against a synthetic transactional Host."""
from contextlib import contextmanager, closing
from datetime import datetime, timezone
import sqlite3
import tempfile
from pathlib import Path

from workflow import Workflow, settings, due_day, source_proof, finish_dream


def reject(fn):
    try:
        fn()
    except (ValueError, PermissionError):
        return
    raise AssertionError("negative path accepted")


class Host:
    def __init__(self):
        self.facts = {i: dict(owner="self", revision=1, visible=True, visibility="private") for i in range(1, 515)}
        self.allowed = True
        self.writes = {}
        self.runs = {"day": "running"}
        self.pages = []

    @contextmanager
    def transaction(self):
        yield self

    def read(self, ids):
        self.pages.append(len(ids))
        return {i: self.facts[i] for i in ids if i in self.facts}

    def require_grant(self, kind, owner):
        if not self.allowed:
            raise PermissionError(kind)

    def lookup(self, job):
        return self.writes.get(job)

    def apply(self, job, kind, owner, paid):
        assert job not in self.writes
        self.writes[job] = "receipt-" + paid
        return self.writes[job]

    def run_status(self, run):
        return self.runs[run]

    def check_clusters(self, run):
        assert run == "day"

    def max_state_event_id(self):
        return 724

    def now(self):
        return "2026-12-28T00:00:00Z"

    def publish(self, run, status, watermark, instant):
        self.runs[run] = status
        return watermark, instant


def exercise(card):
    with tempfile.TemporaryDirectory() as tmp, closing(sqlite3.connect(Path(tmp) / "ops")) as db:
        host = Host()
        flow = Workflow(db)
        if card == "EXT-079":
            assert settings({}) == dict(enabled=True, batches=32, output_tokens=16384, poll_seconds=60,
                                        timezone="Asia/Shanghai", hour=5, reflection_hours=[4, 12, 20])
            for bad in ("", "4,", "-1", "24", "4, noon"):
                reject(lambda: settings({"MEMORY_SELF_REFLECTION_SCHEDULE_HOURS": bad}))
            reject(lambda: settings({"MEMORY_DREAM_SCHEDULE_HOUR": "24"}))
            old = {"MEMORY_SELF_REFLECTION_MAX_SESSIONS_PER_RUN": "5"}
            assert settings(old)["batches"] == 5
            assert settings(dict(old, MEMORY_SELF_REFLECTION_MAX_BATCHES_PER_RUN="9"))["batches"] == 9
            flow.claim("x", "rust", "audit", "self", [1], host.read)
            reject(lambda: flow.claim("x", "python", "resident", "self", [1], host.read))
            reject(lambda: flow.claim("y", "rust", "dream", "self", [1], host.read))
            flow.claim("r", "python", "resident", "self", [1], host.read)
            flow.checkpoint("r", "profile")
            host.facts[1]["visible"] = False
            reject(lambda: flow.commit("r", host))
            from upkeep_planning import exercise as automatic
            assert len(automatic()) == 7
        elif card == "EXT-033":
            now = datetime(2026, 12, 27, 21, tzinfo=timezone.utc)
            assert due_day(now, settings({})) == "2026-12-28"
            assert due_day(now.replace(hour=20, minute=59), settings({})) == "2026-12-27"
            assert due_day(now, settings({"MEMORY_DREAM_TIMEZONE": "UTC"})) == "2026-12-27"
            assert due_day(now, settings({"MEMORY_DREAM_ENABLED": "false"})) is None
            assert settings({"MEMORY_DREAM_MAX_OUTPUT_TOKENS": "4096"})["output_tokens"] == 4096
            flow.claim("d", "python", "dream", "self", range(1, 514), host.read)
            assert host.pages == [512, 1]
            flow.checkpoint("d", "paid")
            original = host.facts.pop(513)
            reject(lambda: flow.commit("d", host))
            for change in (dict(revision=2), dict(owner="other"), dict(visibility="group")):
                host.facts[513] = dict(original, **change)
                reject(lambda: flow.commit("d", host))
            host.facts[513] = original
            assert flow.commit("d", host) == "receipt-paid"
            reject(lambda: finish_dream(host, "day", "cancelled"))
            assert finish_dream(host, "day", "partial_failed") == (724, host.now())
            assert finish_dream(host, "day", "completed") is None
        elif card == "EXT-035":
            flow.claim("reflect", "python", "reflection", "self", [3], host.read)
            flow.checkpoint("reflect", "original")
            host.allowed = False
            reject(lambda: flow.commit("reflect", host))
            host.allowed = True
            host.writes["reflect"] = "prior-commit"
            assert Workflow(db).commit("reflect", host) == "prior-commit"
            assert flow.commit("reflect", host) == "prior-commit"
            reject(lambda: flow.checkpoint("reflect", "second"))
        elif card in {"EXT-034", "EXT-060"}:
            old = [dict(id=i, state=s) for i, s in enumerate(("pending", "paid", "failed"))]
            flow.archive_rebuild(old, 5)
            Workflow(db).archive_rebuild(old, 5)
            assert db.execute("SELECT count(*) FROM workflow_archive").fetchone()[0] == 3
            reject(lambda: flow.archive_rebuild([dict(old[0], state="changed")], 5))
            reject(lambda: flow.archive_rebuild(old, 4))
            reject(lambda: flow.episode("history", "self", [5], host.read))
            reject(lambda: flow.claim("legacy", "python", "rebuild", "self", [9], host.read))
            assert db.execute("SELECT count(*) FROM maintenance_jobs").fetchone()[0] == 0
            flow.episode("new", "self", [6], host.read)
            flow.checkpoint("new", "paid")
            assert Workflow(db).commit("new", host) == flow.commit("new", host)
            assert len(host.writes) == 1
        elif card in {"EXT-055", "EXT-061"}:
            kind = "dream" if card == "EXT-055" else "reflection"
            preview = dict(kind=kind, job="p", sources=[1], owner="self", paid="paid",
                           proof=source_proof([1], "self", host.read))
            assert flow.import_checkpoint({"kind": kind}, host.read) == "unknown"
            assert flow.import_checkpoint(preview, host.read) == "paid"
            assert Workflow(db).import_checkpoint(preview, host.read) == "paid"
            empty = dict(preview, job="empty", paid="zero", actions=[], receipt="done")
            assert flow.import_checkpoint(empty, host.read) == "applied"
            assert flow.commit("empty", host) == "done"
            del host.facts[1]
            assert flow.import_checkpoint(preview, host.read) == "invalidated"
            reject(lambda: flow.commit("p", host))
            assert not host.writes and host.runs["day"] == "running"
        else:
            raise ValueError(card)
        return dict(card=card, scope="isolated ledger, synthetic host", writes=len(host.writes),
                    receipts=receipt_scenarios(Path(tmp)), pending=["candidate Host transaction"],
                    real_provider=False, paid_calls=0)


def receipt_scenarios(folder):
    """Isolated stdio-contract responses. Never counted as a Host or provider run."""
    from receipts import Ledger

    path = folder / "receipt-ledger.sqlite"
    calls, applications = [], {}
    lost = [True]
    current = [1]

    def rpc(method, params):
        if method == "maintenance.history.page":
            return dict(items=[dict(event=params["event"], offset=0, next_offset=None,
                                    text="evidence", version="source-" + str(current[0]))])
        if method == "maintenance.model.open":
            return dict(origin={"maintenance": "fixture"}, route=params["route"], purpose=params["purpose"])
        if method == "llm.complete":
            calls.append(params["call_id"])
            return dict(request="request-" + params["call_id"])
        if method == "llm.result":
            return dict(receipt=dict(request=params["request"], state="response", erased=False))
        if method == "maintenance.extract.preview":
            actions = ([dict(action="add", subject={"kind": "self", "visibility": "private"},
                             metadata={"kind": "episode"})] if params["purpose"] == "reflect" else [])
            return dict(preview="preview-" + params["key"], inline=True, action_count=len(actions), actions=actions)
        if method == "maintenance.extract.apply":
            operation = params["operation"]
            result = applications.setdefault(operation, dict(operation=operation, preview=params["preview"],
                applied=[dict(ordinal=i, receipt=dict(fact="fact-1", revision=1)) for i in params["approved"]]))
            if lost[0]:
                lost[0] = False
                raise ConnectionError("lost acknowledgement")
            return result
        if method == "maintenance.evidence":
            return dict(items=[dict(fact="fact-1", revision=current[0], source_version="v1", status="active",
                                    body_complete=True, sources_complete=True, source_ids=[6], body="lesson")])
        raise AssertionError(method)

    plan = dict(kind="reflection", scope="own", route="review", events=[6], job="batch")
    with closing(sqlite3.connect(path)) as db:
        ledger = Ledger(db, rpc, {})
        ledger.execute(dict(action="archive", rows=[dict(id="retired", state="paid")], watermark=5))
        paid = ledger.preview(**plan)
        assert paid["count"] == 1
        try:
            ledger.apply("batch", paid["preview"], [0])
        except ConnectionError:
            pass
        else:
            raise AssertionError("missing lost-receipt simulation")
    with closing(sqlite3.connect(path)) as db:
        ledger = Ledger(db, rpc, {"MEMORY_DREAM_MAX_MODEL_CALLS_PER_RUN": "1"})
        assert ledger.preview(**plan) == paid
        reject(lambda: ledger.apply("batch", paid["preview"], []))
        receipt = ledger.apply("batch", paid["preview"], [0])
        assert ledger.apply("batch", paid["preview"], [0]) == receipt
        assert len(applications) == 1 and calls == ["batch"]
        episode = dict(plan, episode="batch", kind="episode", job="new")
        current[0] = 2
        reject(lambda: ledger.preview(**episode))
        current[0] = 1
        ready = ledger.preview(**episode)
        queued = []
        instant = datetime(2026, 12, 27, 21, tzinfo=timezone.utc)
        selectors = [{"scope": "own", "route": "review"}]
        ledger.schedule(selectors, instant, lambda day, job: queued.append((day, job)))
        ledger.schedule(selectors, instant, lambda day, job: queued.append((day, job)))
        assert queued == [("2026-12-28", dict(action="night", day="2026-12-28", plans=[episode]))]
        assert not ledger.unread("own", "another-route")
        assert ledger.apply("new", ready["preview"], [])["facts"] == []
        reject(lambda: ledger.preview(**dict(episode, job="other", kind="dream")))
        assert calls == ["batch", "new"]
        no_dream = Ledger(db, rpc, {"MEMORY_DREAM_ENABLED": "false"})
        assert no_dream.batch([episode], True) == {"state": "disabled"}
        imported = dict(plan, job="prior", events=[8], imported="original-model")
        assert ledger.execute(dict(imported, action="import"))["request"] == "original-model"
        assert calls == ["batch", "new"]
        ledger.forget([6])
        reject(lambda: ledger.status("batch"))
        reject(lambda: ledger.preview(**episode))
        assert ledger.status("prior")["request"] == "original-model"
        return {"host": "synthetic", "model_calls": len(calls), "unique_apply_keys": len(applications)}


def accept(root, output, result):
    """Run against this slot's Host build, never a result from another candidate."""
    import json
    import os
    import subprocess
    import sys
    from rebuild_intake import sha

    def blocked(reason):
        return dict(result, status="BLOCKED", card_status="BLOCKED", pending=[reason])

    build_path = output.parent / "host-build.json"
    host = root.parent / "yuki-core"
    snapshot = root.parent / "source.json"
    transfer = output.parent / "transfer.json"
    if result["slot"]["host"] != "win" or not all(p.is_file() for p in (host, build_path, snapshot, transfer)):
        return blocked("candidate Rust Host and its win Docker build and transfer receipts")
    build = json.loads(build_path.read_bytes())
    source = json.loads(snapshot.read_bytes())
    digest = os.environ["YUKI_SOURCE_SNAPSHOT_SHA256"]
    if (host.is_symlink() or sha(host) != build["binary_sha256"] or build["commit"] != source["host_commit"]
            or build["cargo_lock"] != source["files"]["host/Cargo.lock"]
            or json.loads(transfer.read_bytes())["sha256"] != digest or result["card"] not in source["cards"]
            or source["preparation"] is not False):
        raise ValueError("wrong workflow candidate or phase")
    package = root / "plugins/memory-maintenance"
    runtime = root / "tests/peers/workflow_runtime.py"
    dream = result["card"] in ("EXT-033", "EXT-055")
    if dream:
        methods = json.loads((root.parent / "host/protocol/plugin/maintenance/methods.json").read_bytes())["methods"]
        required = {"maintenance.dream." + m for m in ("begin", "publish", "rollback")}
        if not required <= methods.keys():
            return blocked("Host Dream publication and rollback contract")
    dest = output / "host"
    env = dict(os.environ)
    env.pop("YUKI_V4_LEASE")
    subprocess.run([sys.executable, "-B", str(runtime), "--host", str(host), "--package", str(package),
                    "--out", str(dest), *(["--dream"] if dream else [])], env=env, check=True, timeout=100)
    report = json.loads((dest / "host-workflow.json").read_bytes())
    assert report["source_snapshot"] == digest and report["host_sha256"] == build["binary_sha256"] == sha(host)
    assert report["model"] == "loopback fixture" and report["real_provider"] is False
    assert report["calls"] == (3 if dream else 2) and report["erasure"] == "acknowledged"
    assert report["reflected_request"] and report["episode_preview"] and report["empty_apply"]
    assert report["scheduled"].startswith("scheduled-")
    assert report["archived_states"] == ["pending", "paid", "failed"] and report["frozen_origin"] > 0
    for name in ("plugin-workflow.toml", "python/worker.py", "python/receipts.py", "python/workflow.py"):
        assert report["package"][name] == source["files"]["ext/plugins/memory-maintenance/" + name]
    if result["card"] == "EXT-079":
        # The image's own declaration, with nothing written or approved by a person.
        subprocess.run([sys.executable, "-B", str(root / "tests/peers/upkeep_runtime.py"), "--host", str(host),
                        "--package", str(package), "--out", str(output / "upkeep")], env=env, check=True, timeout=240)
        result["automatic"] = json.loads((output / "upkeep/upkeep.json").read_bytes())
        assert result["automatic"]["host_sha256"] == build["binary_sha256"] and result["automatic"]["nights"] == 4
    if dream:
        assert report["dream_publication"]["published_at"] and report["rollback"]["retracted"] == 1
        assert report["dream_import"]
    return dict(result, scope="candidate Rust Host, installed Python workflow, loopback model and isolated ledger",
                status="PASS", card_status="PASS", pending=[], host_commit=build["commit"],
                host_result=report, provider_billing="not exercised")
