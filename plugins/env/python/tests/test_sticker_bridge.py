"""The sticker plugin on the original Manager: what the Host asks of it, and what it leaves in the environment."""
import asyncio
import gzip
import io
import json
import os
import sys
import tempfile
import tomllib
from base64 import b64encode
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path

from PIL import Image
from tests.unit.test_terminal_environment import manager_at
from yuki.emoji.host_bridge import StickerBridge

DECLARATIONS = Path(__file__).resolve().parents[1] / "deploy/yuki-plugins.toml"
PART = 32 * 1024


def picture(color="red", size=(12, 8)):
    output = io.BytesIO()
    Image.new("RGB", size, color).save(output, format="PNG")
    return output.getvalue()


def noise():
    """A valid picture longer than one part."""
    output = io.BytesIO()
    Image.frombytes("RGB", (200, 200), os.urandom(120000)).save(output, format="PNG")
    return output.getvalue()


@asynccontextmanager
async def environment(tmp_path):
    manager = manager_at(tmp_path)
    try:
        with tempfile.TemporaryDirectory() as folder:
            socket = Path(folder) / "m"
            async with await asyncio.start_unix_server(manager.serve, socket):
                yield manager, socket
    finally:
        await manager.close()


def call(action, **arguments):
    return {"handle": "sticker:1", "operation": "sticker:1", "parent": None, "ordinal": None, "revision": "r",
            "name": "sticker_catalog", "arguments": {"action": action, **arguments}}


async def collect(bridge, content, platform="qq", summary="", source=None):
    """As the Host hands an original over: asked for first, then in parts."""
    digest = sha256(content).hexdigest()
    came = {} if source is None else {"source": source}
    known = await bridge.call(call("lookup", platform=platform, sha256=digest, **came))
    if known["data"]["known"]:
        return None
    for offset in range(0, len(content), PART):
        part = content[offset:offset + PART]
        answer = await bridge.call(call("collect", platform=platform, sha256=digest, size=len(content), offset=offset,
                                        bytes=b64encode(part).decode(), summary=summary, **came))
        assert answer["ok"] and answer["data"]["received"] == offset + len(part)
    return answer["data"]["id"]


async def test_collected_sticker_is_a_file_with_its_words_and_is_found_by_them(tmp_path):
    async with environment(tmp_path) as (manager, socket):
        bridge, content = StickerBridge(socket), noise()
        assert len(content) > PART
        identity = await collect(bridge, content, summary="[开心]")
        files = manager.files.root / "stickers/qq"
        kept = files / f"files/{sha256(content).hexdigest()}.png"
        assert kept.read_bytes() == content
        record = json.loads((files / f"index/{identity}.json").read_text())
        assert record["tags"] == ["[开心]"] and record["is_sticker"] is True and record["description"] == ""
        found = await bridge.call(call("select", platform="qq", goal="开心", emotion=""))
        assert found == {"ok": True, "data": {"sticker": {
            "id": identity, "path": f"/workspace/stickers/qq/files/{kept.name}",
            "sha256": sha256(content).hexdigest(), "mime": "image/png", "tags": ["[开心]"]}}}
        for platform, goal in (("qq", "难过"), ("telegram", "开心")):
            nothing = await bridge.call(call("select", platform=platform, goal=goal, emotion=""))
            assert nothing == {"ok": True, "data": {"sticker": None}}


async def test_same_sticker_after_a_restart_is_neither_copied_nor_retagged(tmp_path):
    async with environment(tmp_path) as (manager, socket):
        identity = await collect(StickerBridge(socket), picture(), summary="大笑")
        record = manager.files.root / f"stickers/qq/index/{identity}.json"
        edited = {**json.loads(record.read_text()), "tags": ["她写的"]}
        record.write_text(json.dumps(edited, ensure_ascii=False))
        kept, = (manager.files.root / "stickers/qq/files").iterdir()
        written = kept.stat().st_mtime_ns
        restarted = StickerBridge(socket)
        assert await collect(restarted, picture(), summary="另一句") is None
        assert json.loads(record.read_text())["tags"] == ["她写的"]
        assert len(list((manager.files.root / "stickers/qq/files").iterdir())) == 1
        assert kept.stat().st_mtime_ns == written


async def describe(bridge, content, tags):
    return await bridge.call(call("annotate", platform="qq", sha256=sha256(content).hexdigest(), description="一只猫在笑",
                                  tags=tags, ocr_text="加油"))


async def test_a_description_is_kept_with_the_sticker_and_found_by_its_words(tmp_path):
    async with environment(tmp_path) as (manager, socket):
        bridge, content = StickerBridge(socket), picture()
        identity = await collect(bridge, content, summary="[图]")
        assert await describe(bridge, content, ["得意", "庆祝"]) == {"ok": True, "data": {"annotated": True}}
        record = json.loads((manager.files.root / f"stickers/qq/index/{identity}.json").read_text())
        assert (record["description"], record["tags"], record["ocr_text"]) == ("一只猫在笑", ["得意", "庆祝"], "加油")
        found = await bridge.call(call("select", platform="qq", goal="庆祝", emotion=""))
        assert found["data"]["sticker"]["id"] == identity


async def test_late_description_does_not_recreate_deleted_metadata(tmp_path):
    """Upstream's tests/unit/test_sticker_deletion.py test: here the Host buys the description and hands it over."""
    async with environment(tmp_path) as (manager, socket):
        bridge, content = StickerBridge(socket), picture()
        identity = await collect(bridge, content)
        metadata = manager.files.root / f"stickers/qq/index/{identity}.json"
        metadata.unlink()
        assert await describe(bridge, content, ["迟到"]) == {"ok": True, "data": {"annotated": False}}
        assert not metadata.exists()
        kept, = (manager.files.root / "stickers/qq/files").iterdir()
        assert kept.read_bytes() == content


def everything(root):
    """Every byte the collection holds, its search cache included."""
    return b"".join(path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file())


async def test_a_sticker_goes_with_the_last_message_it_came_from(tmp_path):
    async with environment(tmp_path) as (manager, socket):
        bridge, content, root = StickerBridge(socket), picture(), manager.files.root / "stickers"
        for platform, source in (("qq", "7:0"), ("telegram", "8:0")):
            await collect(bridge, content, platform, "[甲乙丙]", source)
        assert await collect(bridge, content, source="9:1") is None
        await describe(bridge, content, ["得意洋洋"])
        # Yuki renamed one file and copied it; the bytes are the sticker's all the same.
        kept, = (root / "qq/files").iterdir()
        kept.with_name("copy.png").write_bytes(content)
        await bridge.forget([7])
        assert len(list((root / "qq/files").iterdir())) == 2
        assert await bridge.call(call("release", sources=["9:0"])) == {"ok": True, "data": {"removed": 0, "kept": 0}}
        assert await bridge.call(call("release", sources=["9:1"])) == {"ok": True, "data": {"removed": 1, "kept": 0}}
        assert not list((root / "qq/files").iterdir()) and not list((root / "qq/index").iterdir())
        left = everything(root / "qq")
        assert not any(word.encode() in left for word in ("甲乙", "得意", "一只猫", "加油"))
        assert list((root / "telegram/files").iterdir())
        await bridge.forget([8])
        await bridge.forget([8])
        assert not list((root / "telegram/files").iterdir())


async def test_a_file_of_yukis_own_outlives_the_messages_that_showed_it(tmp_path):
    async with environment(tmp_path) as (manager, socket):
        bridge, content = StickerBridge(socket), picture("blue")
        own = manager.files.root / "stickers/qq/files/mine.png"
        own.parent.mkdir(parents=True)
        own.write_bytes(content)
        await bridge.call(call("rebuild"))
        assert await collect(bridge, content, source="5:0") is None
        await bridge.forget([5])
        assert own.read_bytes() == content


async def test_an_original_whose_message_went_while_it_was_on_the_way_is_not_kept(tmp_path):
    async with environment(tmp_path) as (manager, socket):
        bridge, content = StickerBridge(socket), noise()
        digest = sha256(content).hexdigest()

        async def part(offset, source):
            return await bridge.call(call("collect", platform="qq", sha256=digest, size=len(content), offset=offset,
                                          bytes=b64encode(content[offset:offset + PART]).decode(), summary="",
                                          source=source))

        starts = range(0, len(content), PART)
        for start in starts[:-1]:
            assert (await part(start, "3:0"))["ok"]
        await bridge.forget([3])
        assert await part(starts[-1], "3:0") == {"ok": False, "error": "sticker_source_removed"}
        assert not list((manager.files.root / "stickers").rglob("*.png"))


async def test_no_receipt_while_the_environment_is_away(tmp_path):
    from yuki.emoji.host_bridge import StickerConnection

    sent, connection = [], StickerConnection(tmp_path / "absent")
    connection.send = sent.append
    await connection.reply("h", "forget.request", {"key": "k", "watermark": 1, "sources": [1]})
    answer, = sent
    assert "result" not in answer and answer["error"]["code"] == -32010


async def test_only_what_really_opens_is_offered(tmp_path):
    async with environment(tmp_path) as (_, socket):
        bridge, whole = StickerBridge(socket), noise()
        lottie = gzip.compress(json.dumps({"v": "5", "layers": [], "w": 64, "h": 64}).encode())
        bomb = gzip.compress(b'{"v":"5","layers":[],"w":1,"h":1,"pad":"' + b"x" * (17 * 1024 * 1024) + b'"}')
        for content, words in ((whole[:-4000], "断图"), (lottie[:-20], "断动画"), (bomb, "炸弹"), (whole, "好图"),
                               (lottie, "好动画")):
            await collect(bridge, content, summary=words)
        found = {goal: (await bridge.call(call("select", platform="qq", goal=goal, emotion="")))["data"]["sticker"]
                 for goal in ("断图", "断动画", "炸弹", "好图")}
        assert found["炸弹"] is None
        assert {found[goal]["sha256"] for goal in ("断图", "断动画", "好图")} <= {
            sha256(content).hexdigest() for content in (whole, lottie)}


async def test_broken_transfer_keeps_nothing_and_starts_over(tmp_path):
    async with environment(tmp_path) as (manager, socket):
        bridge, content = StickerBridge(socket), noise()
        digest = sha256(content).hexdigest()

        async def part(offset, data, name=digest):
            return await bridge.call(call("collect", platform="qq", sha256=name, size=len(content), offset=offset,
                                          bytes=b64encode(data).decode(), summary=""))

        broken = {"ok": False, "error": "sticker_transfer_failed"}
        assert await part(PART, content[PART:2 * PART]) == broken
        assert (await part(0, content[:PART]))["data"] == {"received": PART}
        assert await part(PART + 1, content[PART + 1:2 * PART]) == broken
        assert await part(PART, content[PART:2 * PART]) == broken
        # The whole length of other bytes is not the original it is called.
        assert (await part(0, content[:PART]))["ok"]
        assert await part(PART, b"x" * (len(content) - PART)) == broken
        assert not (manager.files.root / "stickers").exists()
        assert await collect(bridge, content) is not None


async def test_index_is_read_and_rebuilt_as_the_command_reports_it(tmp_path):
    async with environment(tmp_path) as (manager, socket):
        bridge = StickerBridge(socket)
        assert await bridge.call(call("status")) == {"ok": True, "data": {"platforms": []}}
        await collect(bridge, picture(), summary="大笑")
        saved = manager.files.root / "stickers/telegram/files/mine.png"
        saved.parent.mkdir(parents=True)
        saved.write_bytes(picture("blue"))
        status = (await bridge.call(call("status")))["data"]["platforms"]
        assert [(p["platform"], p["count"]) for p in status] == [("qq", 1), ("telegram", 0)]
        assert (await bridge.call(call("rebuild", platform="telegram")))["data"] == {
            "files": 1, "assets": 1, "errors": 0}
        assert (await bridge.call(call("rebuild")))["data"] == {"files": 2, "assets": 2, "errors": 0}
        status = (await bridge.call(call("status")))["data"]["platforms"]
        assert status == [{"platform": "qq", "count": 1, "ready": True},
                          {"platform": "telegram", "count": 1, "ready": True}]


async def test_absent_manager_and_other_calls_are_refusals(tmp_path):
    bridge = StickerBridge(tmp_path / "absent")
    for action, arguments in (("status", {}), ("rebuild", {}), ("lookup", {"platform": "qq", "sha256": "0" * 64}),
                              ("select", {"platform": "qq", "goal": "x"})):
        assert await bridge.call(call(action, **arguments)) == {"ok": False, "error": "sandbox_unavailable"}
    assert await bridge.call(call("send")) == {"ok": False, "error": "not_supported"}
    assert await bridge.call({**call("status"), "name": "terminal_exec"}) == {"ok": False, "error": "not_supported"}
    assert await bridge.call(call("lookup")) == {"ok": False, "error": "sticker_index_failed"}


async def test_declared_command_speaks_the_plugin_wire(tmp_path):
    from yuki_plugin_sdk.connection import Binding, Peer
    from yuki_plugin_sdk.host import SCHEMA

    plugins = tomllib.loads(DECLARATIONS.read_text(encoding="utf-8"))["plugins"]
    declared, = (plugin for plugin in plugins if plugin["id"] == "stickers")
    assert declared["erasure_args"] == declared["args"] and declared["env"] == ["YUKI_ENV_MANAGER_SOCKET"]
    grants = sorted(declared["grants"])
    binding = {"namespace": declared["namespace"], "grants": grants, "manifest_revision": "a" * 64,
               "declarations": [{"kind": "tool", "name": tool["name"], "revision": 1} for tool in declared["tools"]]}
    async with environment(tmp_path) as (_, socket):
        env = {"YUKI_PLUGIN_BINDING": json.dumps(binding), "YUKI_ENV_MANAGER_SOCKET": str(socket),
               "PYTHONPATH": os.environ["PYTHONPATH"], "PYTHONDONTWRITEBYTECODE": "1"}
        process = await asyncio.create_subprocess_exec(
            sys.executable, *declared["args"], env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        try:
            async with asyncio.timeout(30):
                welcome = Peer(Binding.from_json(binding)).receive((await process.stdout.readline()).strip()).reply
                welcome["result"]["method_revisions"] += [
                    {"name": name, "revision": rule["revision"]} for name, rule in SCHEMA["methods"].items()
                    if rule["grant"] in grants]
                welcome["result"]["host_schema_revision"] = SCHEMA["schema_revision"]
                frames = [welcome,
                          {"jsonrpc": "2.0", "id": "host-1", "method": "tool.call", "params": call("status")},
                          {"jsonrpc": "2.0", "id": "host-2", "method": "forget.request",
                           "params": {"key": "erase-1", "watermark": 7, "sources": [1]}}]
                for frame in frames:
                    process.stdin.write(json.dumps(frame).encode() + b"\n")
                answers = [json.loads(await process.stdout.readline()) for _ in frames[1:]]
                process.stdin.close()
                assert await process.wait() == 0
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    answers = {answer["id"]: answer["result"] for answer in answers}
    assert answers["host-1"] == {"ok": True, "data": {"platforms": []}}
    assert answers["host-2"] == {"key": "erase-1", "watermark": 7, "proof": "stickers-released:erase-1:7"}
