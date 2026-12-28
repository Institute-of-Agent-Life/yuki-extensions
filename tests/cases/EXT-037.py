"""Authorized on-demand trace query and bounded private diagnostic projection."""
from datetime import datetime, timedelta, timezone
import gzip
import json
import os
import shutil
import sys
import tempfile
import tomllib


def prepare(root, output):
    from control_intake import prepare as exercise
    return "trace-query.json", exercise(root, output, real_plugin=True, export=False)


def rust_reader(root):
    import language_runner as lr
    from handshake_cargo import vendor_sdk

    place = lr.formal_place("trace", root=root, scope=("plugins/trace",))
    try:
        stage = place.work / "trace"
        stage.mkdir()
        source = root / "plugins/trace"
        for name in ("Cargo.lock", "Cargo.toml"):
            shutil.copyfile(source / name, stage / name)
        shutil.copytree(source / "src", stage / "src")
        vendor_sdk(root / "compat/core-037/yuki-plugin-sdk-1.0.0-alpha.11.crate", stage, stage / "Cargo.lock")
        command = ["cargo", "test", "--locked", "--offline", "--target-dir", place.work / "target"]
        result = place.run(command, stage)
        assert "2 passed" in result["stdout"]
    finally:
        place.reclaim()
    if place.escapes() or place.residue() or place.left_running:
        raise RuntimeError("trace build residue")


def run(root, output):
    if not __debug__:
        raise RuntimeError("requires assertions")
    sys.path[:0] = [str(root / "ci/v4"), str(root / "plugins/trace/python")]
    from case_kit import held_slot
    from timeline import Timeline

    held_slot(root, "EXT-037")
    manifest = tomllib.loads((root / "plugins/trace/plugin.toml").read_text())
    assert "command.invoke" not in manifest["grants"] and not manifest.get("commands")
    rust_reader(root)
    now = datetime(2026, 11, 1, tzinfo=timezone.utc)
    item = dict(id=17, source_event_id=11, turn_id="t", work_id="w", conversation_id="group",
                kind="model", actual_model="model-a", preferred_model="model-b",
                request_kind="chat", physical_attempt="attempt-2", quota_class="unknown",
                created_at=now.isoformat(), payload={"body": "canary", "api_key": "canary"},
                metrics={"input_tokens": 41, "before": "canary", "after": "canary"})
    rights = {"metadata"}
    with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as path:
        db = path + "/trace.db"
        allowed = lambda row, permission: permission in rights and row["conversation_id"] == "group"
        trace = Timeline(db, authorized=allowed, capacity=1)
        assert trace.queue(item) and not trace.queue(dict(item, id=18))
        assert trace.drain(now) == ["retained"] and trace.dropped == 1
        assert trace.queue(dict(item, id=18, conversation_id="other"))
        assert trace.drain(now) == ["revoked"]
        for key, identity in (("turn", "t"), ("work", "w"), ("event", "11")):
            page = trace.page(key, identity, now=now)
            assert len(page) == 1 and "metrics" not in page[0] and "cost_micros" not in page[0]
            assert not trace.page(key, identity, now=now, after=17)
        try:
            trace.page("event", 11, now=now, content=True)
        except PermissionError:
            pass
        else:
            raise AssertionError("unapproved content")
        rights.add("content")
        wire = gzip.decompress(trace.export("turn", "t", now=now, content=True))
        assert b"canary" not in wire and json.loads(wire)["items"][0]["metrics"] == {"input_tokens": 41}
        rights.clear()
        assert not trace.page("turn", "t", now=now)
        rights.add("metadata")
        assert trace.queue(dict(item, id=19))
        trace.forget(11)
        assert trace.drain(now) == ["forgotten"]
        trace.db.close()
        trace = Timeline(db, authorized=allowed)
        assert trace.queue(item) and trace.drain(now) == ["forgotten"]
        assert trace.queue(dict(item, id=20, source_event_id=12))
        assert trace.drain(now) == ["retained"] and trace.cleanup(now + timedelta(days=14)) == 1
        trace.db.close()
    return "trace-erasure.json", dict(dropped=1, ttl_days=14, chat_export=False,
                                      pending=["live core authority", "platform process logging"])
