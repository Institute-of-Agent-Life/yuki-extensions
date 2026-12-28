"""Deterministic Host fixture. Makes no network calls and spends no money."""
import asyncio
import hashlib
import io
import json
from pathlib import Path
import sys


def installed(root, card):
    """Run the fixture in the installed media wheel, never in the CI driver's interpreter."""
    sys.path.insert(0, str(root / "ci/v4"))
    import language_runner as lr
    from case_kit import held_slot

    held_slot(root, card)
    unit = root / "plugins/media"
    place = lr.formal_place(card.lower(), root=root, scope=("plugins/media",))
    try:
        place.require(("uv", "python"))
        built = lr.python_wheel(unit, place.work / "dist", place, place.lock)
        worker = lr.worker(unit, built["wheel"], place.work / "runtime", place, place.lock)
        wheel_hash = worker.describe()["wheel_sha256"]
        place.run(["uv", "pip", "install", "--python", worker.python, "--require-hashes",
                   "--only-binary", ":all:", "-r", unit / "inspection-requirements.txt"], place.work)
        probe = place.run([worker.python, "-I", "-B", root / "tests/peers/drawing_host.py",
                           card], place.work)
        report = json.loads(probe["stdout"])
    finally:
        place.reclaim()
    if place.escapes() or place.residue() or place.left_running:
        raise RuntimeError("drawing verification left uncontrolled resources")
    return dict(report, wheel_sha256=wheel_hash)


def png():
    from PIL import Image

    data = io.BytesIO()
    Image.new("RGB", (3, 2), "blue").save(data, "PNG")
    return data.getvalue()


class Host:
    def __init__(self):
        self.release = asyncio.Event()
        self.calls = []
        self.sent = []
        self.files = {"original": png()}
        self.api = False
        self.enabled = True

    async def image_route(self, scope, editing):
        return {"api": self.api, "model": "edit" if editing else "generate", "max_references": 1}

    async def authorize(self, scope, purpose, key):
        if not self.enabled or scope != "owner":
            raise PermissionError("revoked")

    async def open(self, scope, source):
        await self.authorize(scope, "read", source)
        name = source["path"]
        if name == "denied":
            raise PermissionError(name)
        if name not in self.files:
            raise FileNotFoundError(name)
        return self.files[name]

    async def write(self, scope, path, data, key):
        self.files[path] = data

    async def generate(self, route, run, args, originals):
        self.calls.append((run, route["model"]))
        if args["prompt"] == "slow":
            await self.release.wait()
        if args["prompt"] == "lost":
            raise TimeoutError()
        if originals:
            assert originals == [png()] and args["aspect"] == "portrait" and args["format"] == "webp"
            return {"pictures": originals, "reported_cost": 0.12}
        return {"pictures": [png()]}

    async def send(self, scope, key, destination, content, sticker):
        assert content == png()
        self.sent.append(key)
        if key == "lost":
            raise TimeoutError()
        return {"status": "failed" if key == "fail" else "sent", "sticker": sticker}


async def exercise(output, migration):
    from yuki_plugin_media.drawing import Drawings

    output.mkdir(parents=True, exist_ok=True)
    host = Host()
    worker = Drawings(output, host)
    scope = "owner"
    args = {"prompt": "slow"}
    if migration:
        from yuki_plugin_media.draw_history import transfer

        sha = hashlib.sha256(png()).hexdigest()
        choice = {"run_id": "legacy", "index": 0}
        record = dict(scope=scope, id="archive", payment="unknown",
                      run=dict(id="legacy", request="paid-once", status="running", arguments=args),
                      images=[dict(source={"path": name}, sha256=sha, tags=["cheer"])
                              for name in ["original", "missing", "denied"]],
                      deliveries=[dict(key=key, destination="chat", selection=choice, receipt={"status": state})
                                  for key, state in [("first", "sent"), ("second", "claimed"), ("third", "not_sent")]])
        receipt = await transfer(worker, scope, record)
        worker = Drawings(output, host)
        assert receipt == await transfer(worker, scope, record)
        assert [item["state"] for item in receipt["images"]] == ["available", "missing", "revoked"]
        assert (await worker.stickers(scope, "cheer"))[0]["sha256"] == sha
        host.api = True
        assert (await worker.draw(scope, "paid-once", args))["status"] == "unknown"
        for key, expected in [("first", "sent"), ("second", "unknown"), ("third", "not_sent")]:
            assert (await worker.send(scope, key, choice, "chat"))["status"] == expected
        host.enabled = False
        try:
            await transfer(worker, scope, record)
        except PermissionError:
            pass
        else:
            raise AssertionError("revoked export")
        assert not host.calls and not host.sent
        return {"history": receipt, "generated": 0, "resent": 0}

    assert (await worker.draw(scope, "slow", args))["error"] == "no_image_model"
    host.api = True
    pending = await worker.draw(scope, "slow", args, 0)
    assert pending["pending"]
    changed = await asyncio.wait_for(worker.draw(scope, "edit", dict(prompt="change", aspect="portrait", format="webp",
        references=[{"what": "original", "path": "original"}])), timeout=2)
    assert changed["payment"] == "reported" and changed["reported_cost"] == 0.12
    assert changed["images"][0]["format"] == "png" and not host.sent
    assert await worker.preview(scope, changed["run_id"], 0) == png()
    host.release.set()
    assert (await worker.read(scope, pending["run_id"], 2))["payment"] == "unquoted"
    assert (await worker.draw(scope, "lost", {"prompt": "lost"}))["payment"] == "unknown"
    worker = Drawings(output, host)
    assert (await worker.draw(scope, "lost", {"prompt": "lost"}))["status"] == "unknown"
    selection = {"run_id": changed["run_id"], "index": 0}
    for key, state in [("lost", "unknown"), ("fail", "failed"), ("ok", "sent")]:
        for _ in range(2):
            assert (await worker.send(scope, key, selection, "chat"))["status"] == state
    sha = await worker.collect(scope, {"path": "original"}, ["cheer"])
    assert (await worker.stickers(scope, "cheer up"))[0]["sha256"] == sha
    assert (await worker.send(scope, "sticker", {"sticker": sha}, "chat"))["sticker"]
    assert len(host.calls) == 3 and host.sent == ["lost", "fail", "ok", "sticker"]
    return {"routes": host.calls, "deliveries": host.sent, "payment": changed["payment"], "provider": "fixture"}


if __name__ == "__main__":
    migration = {"EXT-032": False, "EXT-056": True}[sys.argv[1]]
    print(json.dumps(asyncio.run(exercise(Path.cwd() / "drawings", migration))))
