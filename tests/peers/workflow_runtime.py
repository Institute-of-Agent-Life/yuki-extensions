"""Run against a candidate Rust Host and a loopback model. No real provider is contacted."""
import argparse
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import time
import tomllib

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ci"))
from rebuild_intake import ACTOR, Owner, sha, wait_for, write


def install(owner, package, entry, port, dream):
    spec = tomllib.loads((package / "plugin-workflow.toml").read_text())
    if dream:
        spec["grants"].extend(spec["dream"]["methods"])
    methods = [m for m in spec["grants"] if m.startswith("maintenance.")]
    fields = {k: spec[k] for k in ("id", "grants", "env")}
    fields.update(namespace=spec["id"], program=sys.executable)
    for name in ("args", "erasure_args"):
        fields[name] = [*spec[name][:-1], str(package / spec[name][-1])]
    policy = "\n[[plugins]]\n" + "\n".join(f"{k}={json.dumps(v)}" for k, v in fields.items())
    policy += (f'\n[plugins.maintenance.scopes.own]\nactor="{ACTOR}"\nentry="{entry}"\n'
               f'methods={json.dumps(methods)}\npurposes=["reflect","dream","distill"]\nroutes=["review"]\n'
               f'write_subject={{kind="self",visibility="private",entry="{entry}"}}\n'
               '\n[plugins.aux_routes.review]\npurposes=["reflect","dream","distill"]\norigins=["maintenance"]\n'
               f'entries=["{entry}"]\n[plugins.aux_routes.review.profile]\n'
               f'endpoint="http://127.0.0.1:{port}/model"\nmodel="workflow-fixture"\n'
               'name="Local fixture"\nmerge_ms=0\nroot_slots=1\nmax_input_units=1000000\nmax_output=16384\n')
    with (owner.data / "yuki.toml").open("a", encoding="utf-8") as config:
        config.write(policy)
    owner.probe_root.chmod(0o700)
    for name in spec["env"]:
        owner.env.pop(name, None)
    owner.env["YUKI_MEMORY_WORKFLOW_JOBS"] = str(owner.probe_root)
    return spec["id"]


def exercise(host, package, out, work, *, dream=False):
    if not __debug__:
        raise RuntimeError("assertions required")
    model_peer = runpy.run_path(str(ROOT / "tests/cases/EXT-035.py"))["model_peer"]
    if os.environ.get("YUKI_V4_LEASE"):
        raise RuntimeError("strip the slot token before starting the Host")
    owner = Owner(work, host, out)

    def submit(name, **body):
        path = owner.probe_root / (name + ".job")
        temp = path.with_suffix(".tmp")
        write(temp, body)
        temp.replace(path)
        return wait_for(path.with_suffix(".result"), timeout=20)

    text = "I kept the original receipt."
    with owner.running():
        owner.op("person", "create", ACTOR)
        user = owner.op("account", "open", "qq", "workflow", "200", 1, "--person", ACTOR, "--start", 1)
        bot = owner.op("account", "open", "qq", "workflow", "100", 1, "--start", 1)
        entry = owner.op("entry", "private", user["assignment"], bot["assignment"])["entry"]
        frame = dict(source="workflow-1", account=user["account"], bot_stage=bot["assignment"],
                     reply_bot="100", kind="message", occurred=100, observed=100,
                     segments=[dict(type="text", text=text)])
        legacy = owner.op("ingress", "record", json.dumps(dict(frame, source="workflow-old",
                          occurred=99, observed=99)), "--accept")["event"]
        event = owner.op("ingress", "record", json.dumps(frame), "--accept")["event"]
        assert 0 < legacy < event
    with model_peer() as (port, model, requests, _, _):
        plugin = install(owner, package, entry, port, dream)
        plan = dict(action="preview", kind="reflection", job="batch-1", scope="own", route="review", events=[event])
        model["actions"] = [dict(action="add", subject=dict(kind="self", visibility="private", entry=entry),
                                 fact_key="first-episode", body=text, metadata=dict(kind="episode"),
                                 evidence=[dict(kind="event", id=event, quote=text)])]
        with owner.running():
            archived = dict(action="archive", rows=[dict(id=i, state=state) for i, state in
                            enumerate(("pending", "paid", "failed"), 1)], watermark=legacy)
            assert submit("archive", **archived)["state"] == "archived"
            assert submit("changed-origin", **dict(archived, watermark=event))["state"] == "not_completed"
            assert submit("legacy", **dict(plan, job="legacy", events=[legacy]))["state"] == "not_completed"
            assert submit("retired", **dict(plan, kind="rebuild"))["state"] == "not_completed"
            assert not requests
            paid = submit("paid", **plan)
            assert paid["state"] == "preview" and paid["count"] == 1, paid
            assert len(requests) == 1 and not owner.facts()
        with owner.running():
            assert submit("same", **plan) == paid and len(requests) == 1
            assert submit("import-paid", **dict(plan, action="import", imported=paid["request"])) == paid
            assert submit("wrong-request", **dict(plan, action="import", imported="other"))["state"] == "not_completed"
            assert submit("overlap", **dict(plan, job="batch-2"))["state"] == "not_completed"
            apply = dict(action="apply", job="batch-1", preview=paid["preview"], approved=[0])
            receipt = submit("apply", **apply)
            assert receipt["state"] == "applied" and receipt["request"] == paid["request"], receipt
            assert owner.facts() == [("first-episode", 1)]
            assert submit("changed", **dict(apply, approved=[]))["state"] == "not_completed"
        with owner.running():
            assert submit("again", **apply) == receipt
            assert submit("reimport", **archived)["state"] == "archived"
            assert owner.facts() == [("first-episode", 1)] and len(requests) == 1
            reflection = model["actions"][0]
            model["actions"] = []
            unread = dict(action="unread", scope="own", route="review")
            candidate, = submit("new-episodes", **unread)["plans"]
            assert candidate["events"] == [event] and candidate["episode"] == "batch-1"
            new = dict(candidate, action="preview")
            if dream:
                begin = dict(action="dream.begin", run="night-1", scope="own",
                             jobs=[candidate["job"], "merge-1", "invalid-cluster"])
                assert submit("begin", **begin)["status"] == "running"
            schedule = owner.probe_root / "night.schedule"
            write(schedule, [dict(scope="own", route="review")])
        with owner.running():
            until = time.monotonic() + 15
            while not (files := list(owner.probe_root.glob("scheduled-*.job"))):
                if time.monotonic() > until:
                    raise TimeoutError("missing scheduled review window")
                time.sleep(.05)
            scheduled, = files
            assert json.loads(scheduled.read_bytes())["plans"] == [candidate]
            review = wait_for(scheduled.with_suffix(".result"), timeout=20)
            assert review["state"] == "review_required" and review["remaining"] == 0
            scheduled_result, = review["results"]
            assert scheduled_result.pop("job") == candidate["job"]
            assert scheduled_result["state"] == "preview"
        with owner.running():
            assert submit("pending-episodes", **unread)["plans"] == [candidate]
            assert list(owner.probe_root.glob("scheduled-*.job")) == [scheduled]
            schedule.unlink()
            distilled = submit("distill", **new)
            assert distilled == scheduled_result and len(requests) == 2
            assert distilled["state"] == "preview" and distilled["count"] == 0, distilled
            empty = dict(action="apply", job=candidate["job"], preview=distilled["preview"], approved=[])
            settled = submit("empty", **empty)
            assert settled["facts"] == [] and submit("repeat-empty", **empty) == settled
            assert submit("consumed", **unread)["plans"] == []
            assert submit("duplicate", **dict(new, job="distill-2"))["state"] == "not_completed"
            assert len(requests) == 2
            extra = {}
            if dream:
                publish = dict(action="dream.publish", run="night-1", scope="own",
                               status="partial_failed", failed=["invalid-cluster"])
                assert submit("premature", **publish)["state"] == "not_completed"
                model["actions"] = [dict(reflection, metadata={"kind": "fact"}, fact_key="merge-fact",
                                         body="The original receipt was retained.")]
                merge = dict(new, kind="dream", job="merge-1")
                merged = submit("merge", **merge)
                assert merged["count"] == 1 and len(requests) == 3
        with owner.running():
            assert submit("resumed", action="status", job=candidate["job"]) == settled
            if dream:
                assert submit("import-merge", **dict(merge, action="import", imported=merged["request"])) == merged
                applied = submit("merge-apply", action="apply", job="merge-1",
                                 preview=merged["preview"], approved=[0])
                assert len(applied["facts"]) == 1 and ("merge-fact", 1) in owner.facts()
                publication = submit("publish", **publish)
                assert publication["status"] == "partial_failed" and publication["published_at"]
                assert publication["operations"] == [settled["operation"], applied["operation"]]
                assert submit("changed-finish", **dict(publish, status="completed", failed=[]))["state"] == "not_completed"
        with owner.running():
            if dream:
                replayed = submit("repeat-publish", **publish)
                assert replayed == dict(publication, replayed=True)
                rollback = dict(action="dream.rollback", scope="own", operation=applied["operation"])
                assert submit("mixed", **dict(rollback, run="night-1"))["state"] == "not_completed"
                assert submit("unknown", **dict(rollback, operation="missing"))["state"] == "not_completed"
                reverted = submit("undo", **rollback)
                assert reverted["retracted"] == 1
                assert submit("repeat-undo", **rollback)["retracted"] == 0
                assert submit("undo-run", action="dream.rollback", scope="own", run="night-1")["retracted"] == 0
                for state in ("completed", "failed"):
                    run = "empty-" + state
                    assert submit(run, **dict(begin, run=run, jobs=[]))["status"] == "running"
                    finish = submit(run + "-end", action="dream.publish", scope="own", run=run, status=state)
                    assert finish["status"] == state and (finish["published_at"] is None) == (state == "failed")
                extra.update(dream_publication=publication, rollback=reverted, dream_import=merged["request"])
            assert len(requests) == (3 if dream else 2)
            # Operator readiness precedes plugin initialization. Require this
            # generation to answer a fresh job before testing live erasure.
            assert submit("before-erase", action="status", job="batch-1") == receipt
            owner.op("privacy", "erase", "erase-source", ACTOR, json.dumps([event]))
            until = time.monotonic() + 12
            while owner.op("privacy", "pending", plugin)["obligations"]:
                if time.monotonic() > until:
                    raise TimeoutError("Host has pending erasure obligations")
                time.sleep(.05)
            for name in ("paid", "new-episodes", "pending-episodes", "import-paid", "distill", "publish",
                         "merge", "undo", "repeat-undo", "undo-run", "resumed", "before-erase", scheduled.stem):
                assert not (owner.probe_root / (name + ".job")).exists()
                assert not (owner.probe_root / (name + ".result")).exists()
        with owner.running():
            assert submit("erased", **plan)["state"] == "not_completed"
            assert submit("erased-paid", **dict(plan, action="import", imported=paid["request"]))["state"] == "not_completed"
            assert len(requests) == (3 if dream else 2)
        return dict(host_sha256=sha(host), worker_sha256=sha(package / "python/worker.py"),
                    model="loopback fixture", calls=len(requests), reflection=receipt["receipt_sha256"],
                    episode_preview=distilled["preview"], erasure="acknowledged", real_provider=False,
                    reflected_request=paid["request"], empty_apply=settled["receipt_sha256"],
                    scheduled=scheduled.stem, frozen_origin=archived["watermark"], archived_states=[r["state"] for r in archived["rows"]],
                    package={name: sha(package / name) for name in ("plugin-workflow.toml", "python/worker.py",
                             "python/receipts.py", "python/workflow.py")},
                    source_snapshot=os.environ.get("YUKI_SOURCE_SNAPSHOT_SHA256"), **extra)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for key in ("host", "package", "out"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--dream", action="store_true")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        report = exercise(args.host.resolve(strict=True), args.package.resolve(strict=True),
                          args.out.resolve(), Path(tmp), dream=args.dream)
    write(args.out / "host-workflow.json", report)
