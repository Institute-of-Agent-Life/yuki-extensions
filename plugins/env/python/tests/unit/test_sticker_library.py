"""Upstream 4.2.1's tests/unit/test_sticker_library.py on this plugin's library.

The test bodies are upstream's. The fixture hands an original over as its bytes, because the Host keeps the original
cache; what upstream says about paid descriptions and published artifacts is the Host's and is not here.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import zlib
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from PIL import Image

from yuki.emoji.library import EmojiLibrary
from yuki.emoji.sticker_index import StickerIndex
from yuki.workspace.store import WorkspaceStore

pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="Persistent environment uses Linux FDs/flock"
)


async def media_io(function, *args):
    """Finish a file operation off the loop, as upstream's yuki.media.io does."""
    return await asyncio.shield(asyncio.to_thread(function, *args))


@pytest.fixture
def socket_dir():
    with tempfile.TemporaryDirectory(prefix="yk-") as directory:
        yield Path(directory).resolve()


class LocalDirectoryBridge:
    """The Manager's two calls on a real directory: the standalone engine and one whole written file."""

    def __init__(self, root):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.calls = []

    async def execute(self, method, args, *, request_id):
        self.calls.append((method, args))
        assert method == "sticker_index"
        return await media_io(StickerIndex(self.root).execute, args)

    async def write(self, args, stream, *, request_id):
        self.calls.append(("workspace_copy", args))
        content = await stream(args["size"])
        assert len(content) == args["size"] and hashlib.sha256(content).hexdigest() == args["sha256"]
        target = self.root / args["destination"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        return {"path": "/workspace/" + args["destination"], "size": len(content), "sha256": args["sha256"]}


@pytest.fixture
def library(tmp_path):
    bridge = LocalDirectoryBridge(tmp_path / "files")
    return EmojiLibrary(bridge), bridge


async def seed_cached_sticker(value, content, *, platform, tags=(), is_sticker=False, request_id=""):
    return await value.store(content, platform=platform, is_sticker=is_sticker, tags=tags)


def picture(color="red") -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (12, 8), color).save(output, format="PNG")
    return output.getvalue()


def index_path(bridge, asset):
    return bridge.root / f"stickers/{asset.platform}/index/{asset.id}.json"


def edit(bridge, asset, **changes):
    path = index_path(bridge, asset)
    record = json.loads(path.read_text())
    record.update(changes)
    path.write_text(json.dumps(record, ensure_ascii=False))
    return path


async def test_file_unique_source_and_platform_catalogs(library):
    value, bridge = library
    qq = await seed_cached_sticker(value, picture(), platform="qq", tags=("大笑",))
    tg = await seed_cached_sticker(value, picture(), platform="telegram", tags=("反讽",))
    third = await seed_cached_sticker(value, picture(), platform="matrix", tags=("😂",))
    assert len({qq.id, tg.id, third.id}) == 3 and qq.sha256 == tg.sha256
    assert (await value.select("大笑", platform="qq")).id == qq.id
    assert await value.select("反讽", platform="qq") is None
    assert (await value.select("😂", platform="matrix")).id == third.id
    assert json.loads(index_path(bridge, qq).read_text())["tags"] == ["大笑"]


async def test_duplicate_original_avoids_copy_and_renamed_file_stays_canonical(library):
    value, bridge = library
    asset = await seed_cached_sticker(value, picture(), platform="qq", tags=("大笑",))
    old = bridge.root / asset.relative_path
    renamed = old.with_name("my picture.png")
    old.rename(renamed)
    await value.rebuild()
    bridge.calls.clear()
    second = await seed_cached_sticker(value, picture(), platform="qq")
    assert second.id == asset.id and second.relative_path.endswith("my picture.png")
    assert not any(method == "workspace_copy" for method, _ in bridge.calls)
    assert len(list(renamed.parent.iterdir())) == 1


async def test_native_repeat_updates_only_real_sticker_fact(library):
    value, bridge = library
    first = await seed_cached_sticker(value, picture(), platform="qq", tags=("manual_tag",))
    assert not first.is_sticker
    bridge.calls.clear()
    native = await seed_cached_sticker(value, picture(), platform="qq", is_sticker=True)
    assert native.id == first.id and native.is_sticker and native.tags == ("manual_tag",)
    assert json.loads(index_path(bridge, native).read_text())["is_sticker"] is True
    assert not any(method == "workspace_copy" for method, _ in bridge.calls)


async def test_terminal_tags_update_and_actual_facts_rebuild(library):
    value, bridge = library
    asset = await seed_cached_sticker(value, picture(), platform="qq", tags=("旧tag",))
    path = edit(
        bridge,
        asset,
        tags=["反讽", "幸灾乐祸"],
        description="故作开心",
        id="wrong-id",
        mime_type="application/fake",
        relative_path="not-the-real-file",
    )
    await value.rebuild()
    selected = await value.select("反讽", platform="qq")
    assert selected.id == asset.id and selected.relative_path == asset.relative_path
    assert selected.mime_type == "image/png" and selected.description == ""
    assert json.loads(path.read_text())["description"] == "故作开心"
    edit(bridge, selected, tags=["新tag"])
    await media_io(StickerIndex(bridge.root).update, str(path.relative_to(bridge.root)))
    assert (await value.select("新tag", platform="qq")).id == asset.id
    assert await value.select("反讽", platform="qq") is None


async def test_delete_metadata_never_restores_cached_tags(library):
    value, bridge = library
    asset = await seed_cached_sticker(value, picture(), platform="qq", tags=("cachedold",))
    await value.rebuild()
    index_path(bridge, asset).unlink()
    assert await value.select("cachedold", platform="qq") is None
    await value.rebuild()
    assert json.loads(index_path(bridge, asset).read_text())["tags"] == []
    assert await value.select("cachedold", platform="qq") is None


async def test_collecting_a_new_original_normally_overwrites_its_destination(library):
    value, bridge = library
    first = await seed_cached_sticker(value, picture(), platform="qq")
    old = bridge.root / first.relative_path
    old.write_bytes(picture("blue"))
    actual = await seed_cached_sticker(
        value, picture(), platform="qq", request_id="new-real-original"
    )
    assert old.read_bytes() == picture()
    assert actual.relative_path == first.relative_path
    assert (bridge.root / actual.relative_path).read_bytes() == picture()
    result = await value.rebuild()
    assert result["assets"] == 1


async def test_explicit_copied_json_carries_tags_but_plain_image_copy_does_not(library):
    value, bridge = library
    original = await seed_cached_sticker(value, picture(), platform="qq", tags=("原库标签",))
    for platform in ("telegram", "matrix"):
        target = bridge.root / f"stickers/{platform}/files" / Path(original.relative_path).name
        target.parent.mkdir(parents=True)
        shutil.copyfile(bridge.root / original.relative_path, target)
    target_index = bridge.root / "stickers/telegram/index/copied.json"
    target_index.parent.mkdir()
    shutil.copyfile(index_path(bridge, original), target_index)
    await value.rebuild()
    copied = await value.select("原库标签", platform="telegram")
    assert copied is not None and copied.id != original.id
    assert copied.relative_path.startswith("stickers/telegram/files/")
    assert await value.select("原库标签", platform="matrix") is None


@pytest.mark.parametrize("damage", ["delete", "corrupt", "partial"])
async def test_cold_cache_waits_for_actual_rebuild(library, damage):
    value, bridge = library
    asset = await seed_cached_sticker(value, picture(), platform="qq", tags=("😂",))
    await value.rebuild()
    cache = bridge.root / "stickers/qq/search.sqlite3"
    if damage == "delete":
        cache.unlink()
    elif damage == "corrupt":
        cache.write_bytes(b"not SQLite")
    else:
        with closing(sqlite3.connect(cache)) as db:
            db.execute("PRAGMA user_version=0")
            db.execute("DELETE FROM terms")
    assert (await value.select("😂", platform="qq")).id == asset.id


async def test_corrupt_later_index_page_rebuilds_from_files(library):
    value, bridge = library
    asset = await seed_cached_sticker(
        value,
        picture(),
        platform="qq",
        tags=tuple(f"word{number:04}" for number in range(4000)),
    )
    await value.rebuild()
    cache = bridge.root / "stickers/qq/search.sqlite3"
    with closing(sqlite3.connect(cache)) as db:
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        pages = db.execute(
            "SELECT pageno FROM dbstat WHERE name='sqlite_autoindex_terms_1' "
            "AND pagetype='leaf' ORDER BY pageno"
        ).fetchall()
    assert len(pages) > 1
    with cache.open("r+b") as file:
        file.seek((pages[-1][0] - 1) * page_size)
        file.write(b"\xff")
    # The header and initial leaf are still readable; failure occurs during the query.
    assert StickerIndex(bridge.root).ready("qq")
    assert (await value.select("word3999", platform="qq")).id == asset.id


def test_search_keeps_a_cache_repaired_by_another_writer(tmp_path):
    index = StickerIndex(tmp_path)
    directory = index.directory("qq")
    directory.mkdir(parents=True)
    cache = directory / "search.sqlite3"
    with closing(sqlite3.connect(cache)) as db:
        db.executescript(
            "CREATE TABLE assets(id TEXT PRIMARY KEY);"
            "CREATE TABLE terms(term TEXT NOT NULL, asset_id TEXT NOT NULL,"
            "PRIMARY KEY(term, asset_id));"
        )
        db.execute("PRAGMA user_version=2")
        db.execute("INSERT INTO terms(term, asset_id) VALUES ('kept', 'kept')")
        db.commit()
    good = cache.read_bytes()
    cache.write_bytes(b"not a database")
    real = index.cache_writer

    @contextmanager
    def repaired(platform):
        cache.write_bytes(good)
        with real(platform):
            yield

    index.cache_writer = repaired
    assert index.search("qq", "absent") == {"items": [], "scores": []}
    assert cache.read_bytes() == good


async def test_program_sql_error_does_not_erase_a_healthy_cache(library):
    value, bridge = library
    await seed_cached_sticker(value, picture(), platform="qq", tags=("valid",))
    await value.rebuild()
    engine = StickerIndex(bridge.root)
    cache = bridge.root / "stickers/qq/search.sqlite3"

    def erroneous_query(*args, **kwargs):
        with closing(sqlite3.connect(cache)) as db:
            return db.execute("SELECT missing_program_column FROM terms").fetchall()

    engine._search_ready = erroneous_query
    with pytest.raises(sqlite3.OperationalError, match="missing_program_column"):
        engine.search("qq", "valid")
    assert cache.exists() and engine.ready("qq")


async def test_changed_cache_schema_rebuilds_from_canonical_files(library):
    value, bridge = library
    asset = await seed_cached_sticker(value, picture(), platform="qq", tags=("valid",))
    await value.rebuild()
    cache = bridge.root / "stickers/qq/search.sqlite3"
    with closing(sqlite3.connect(cache)) as db:
        db.execute("ALTER TABLE terms RENAME COLUMN asset_id TO other_column")
    assert (await value.select("valid", platform="qq")).id == asset.id


async def test_cache_deleted_again_after_completed_build_uses_actual_cold_result(library):
    value, bridge = library
    asset = await seed_cached_sticker(value, picture(), platform="qq", tags=("valid",))
    execute = bridge.execute
    deleted = False

    async def remove_once(method, arguments, *, request_id):
        nonlocal deleted
        result = await execute(method, arguments, request_id=request_id)
        if method == "sticker_index" and arguments["command"] == "rebuild" and not deleted:
            deleted = True
            (bridge.root / "stickers/qq/search.sqlite3").unlink()
        return result

    bridge.execute = remove_once
    assert (await value.select("valid", platform="qq")).id == asset.id
    assert deleted


async def test_bad_json_does_not_disable_other_assets(library):
    value, bridge = library
    bad = await seed_cached_sticker(value, picture(), platform="qq", tags=("broken_tag",))
    good = await seed_cached_sticker(value, picture("green"), platform="qq", tags=("valid_tag",))
    index_path(bridge, bad).write_text("{")
    result = await value.rebuild()
    assert result["errors"] == 1
    assert (await value.select("valid_tag", platform="qq")).id == good.id
    assert await value.select("broken_tag", platform="qq") is None


async def test_large_valid_png_saves_and_indexes_without_pixel_decode(library):
    value, bridge = library

    def chunk(kind, content):
        return (
            struct.pack(">I", len(content))
            + kind
            + content
            + struct.pack(">I", zlib.crc32(kind + content))
        )

    encoder = zlib.compressobj(9)
    compressed = b"".join(encoder.compress(b"\0" * 18001) for _ in range(10000)) + encoder.flush()
    content = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 18000, 10000, 8, 0, 0, 0, 0))
        + chunk(b"IDAT", compressed)
        + chunk(b"IEND", b"")
    )
    asset = await seed_cached_sticker(value, content, platform="qq", tags=("大图",))
    assert asset.image_format == "PNG"
    assert (bridge.root / asset.relative_path).read_bytes() == content
    assert (await value.select("大图", platform="qq")).id == asset.id


def test_actual_standalone_helper_runs_without_bot_package(tmp_path):
    from yuki.emoji import sticker_index

    isolated = tmp_path / "runtime"
    isolated.mkdir()
    shutil.copyfile(sticker_index.__file__, isolated / "sticker_index.py")
    shutil.copyfile(Path(sticker_index.__file__).with_name("media.py"), isolated / "media.py")
    workspace = tmp_path / "workspace"
    raw = workspace / "stickers/other/files/manual.png"
    raw.parent.mkdir(parents=True)
    raw.write_bytes(picture())
    result = subprocess.run(
        [
            sys.executable,
            str(isolated / "sticker_index.py"),
            "--workspace",
            str(workspace),
            "rebuild",
        ],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": ""},
        cwd=isolated,
    )
    assert json.loads(result.stdout)["assets"] == 1


def test_actual_manager_imports_with_only_its_deployment_source_closure(tmp_path):
    import yuki

    source = Path(yuki.__file__).parent
    installed = tmp_path / "installed" / "yuki"
    installed.mkdir(parents=True)
    shutil.copyfile(source / "__init__.py", installed / "__init__.py")
    for directory in ("sandbox", "workspace"):
        shutil.copytree(source / directory, installed / directory)
    code = (
        "import sys; "
        f"sys.path.insert(0, {str(installed.parent)!r}); "
        "from yuki.sandbox.persistent import PersistentManager; "
        "assert not any(name.split('.')[0] in {'PIL','sqlalchemy','pydantic','nonebot'} "
        "for name in sys.modules); print('manager source closure imported')"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", code],
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.strip() == "manager source closure imported"


async def test_actual_manager_helper_and_file_close_drain(tmp_path):
    from yuki.sandbox.persistent import PersistentManager

    store = WorkspaceStore(tmp_path / "store")
    owner = PersistentManager(
        tmp_path / "manager", store, "test", "", "", tmp_path / "home", testing=True
    )
    raw = owner.files.root / "stickers/qq/files/real.png"
    raw.parent.mkdir(parents=True)
    raw.write_bytes(picture())
    assert (await owner.sticker_index({"command": "rebuild"}))["assets"] == 1
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    def blocked(*args):
        entered.set()
        release.wait()
        finished.set()
        return {"size": 0}

    owner.file_operation = blocked
    task = asyncio.create_task(owner.file_request("workspace_media_read", {}, "drain"))
    await asyncio.to_thread(entered.wait)
    task.cancel()
    closing = asyncio.create_task(owner.close())
    await asyncio.sleep(0)
    assert not closing.done() and not task.done() and not finished.is_set()
    release.set()
    await asyncio.gather(task, closing, return_exceptions=True)
    assert finished.is_set()


async def test_rebuild_preserves_completed_update_and_concurrent_collection(library):
    value, bridge = library
    original = await seed_cached_sticker(value, picture(), platform="qq", tags=("oldterm",))
    await value.rebuild()
    engine = StickerIndex(bridge.root)
    entered, release = threading.Event(), threading.Event()
    original_facts = engine.facts

    def delayed(path, **kwargs):
        result = original_facts(path, **kwargs)
        entered.set()
        release.wait()
        return result

    engine.facts = delayed
    rebuilding = asyncio.create_task(media_io(engine.rebuild))
    await asyncio.to_thread(entered.wait)
    path = edit(bridge, original, tags=["newterm"])
    await media_io(StickerIndex(bridge.root).update, str(path.relative_to(bridge.root)))
    new = await seed_cached_sticker(value, picture("green"), platform="qq", tags=("concurrent",))
    release.set()
    await rebuilding
    assert (await value.select("newterm", platform="qq")).id == original.id
    assert await value.select("oldterm", platform="qq") is None
    assert (await value.select("concurrent", platform="qq")).id == new.id


async def test_stale_candidate_cleanup_keeps_completed_new_metadata_update(library):
    value, bridge = library
    asset = await seed_cached_sticker(value, picture(), platform="qq", tags=("oldterm",))
    await value.rebuild()
    edit(bridge, asset, tags=["temporary"])
    engine = StickerIndex(bridge.root)
    entered, release = threading.Event(), threading.Event()
    original = engine.facts

    def blocked(path, **kwargs):
        facts = original(path, **kwargs)
        entered.set()
        release.wait()
        return facts

    engine.facts = blocked
    old_query = asyncio.create_task(media_io(engine.search, "qq", "oldterm"))
    await asyncio.to_thread(entered.wait)
    path = edit(bridge, asset, tags=["newterm"])
    await media_io(StickerIndex(bridge.root).update, str(path.relative_to(bridge.root)))
    assert (await value.select("newterm", platform="qq")).id == asset.id
    release.set()
    assert (await old_query)["items"] == []
    assert (await value.select("newterm", platform="qq")).id == asset.id


async def test_deleted_candidates_beyond_a_page_do_not_hide_real_file(library):
    value, bridge = library
    assets = [
        await seed_cached_sticker(
            value, picture((index, 10, 20)), platform="qq", tags=("samequery",)
        )
        for index in range(23)
    ]
    await value.rebuild()
    ordered = sorted(assets, key=lambda asset: asset.id)
    for asset in ordered[:-1]:
        (bridge.root / asset.relative_path).unlink()
    assert (await value.select("samequery", platform="qq")).id == ordered[-1].id


@pytest.mark.parametrize("format", ["WEBP", "GIF"])
async def test_animation_facts_survive_fast_lookup_and_selection(library, format):
    value, bridge = library
    output = io.BytesIO()
    Image.new("RGB", (12, 8), "red").save(
        output,
        format=format,
        save_all=True,
        append_images=[Image.new("RGB", (12, 8), "blue")],
        duration=200,
        loop=0,
    )
    content = output.getvalue()
    first = await seed_cached_sticker(
        value, content, platform="telegram", tags=("animation",), is_sticker=True
    )
    duplicate = await seed_cached_sticker(value, content, platform="telegram")
    selected = await value.select("animation", platform="telegram")
    assert first.animated and duplicate.animated and selected.animated
    assert first.frame_count == duplicate.frame_count == selected.frame_count == 2
    assert (bridge.root / selected.relative_path).read_bytes() == content


async def test_real_processes_choose_one_complete_atomic_metadata_winner(tmp_path):
    from yuki.emoji import sticker_index

    raw = tmp_path / "stickers/qq/files/shared.png"
    raw.parent.mkdir(parents=True)
    raw.write_bytes(picture())
    request = json.dumps(
        {
            "command": "catalog",
            "platform": "qq",
            "path": "stickers/qq/files/shared.png",
            "tags": ["complete"],
        }
    ).encode()

    async def create():
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            sticker_index.__file__,
            "--workspace",
            str(tmp_path),
            "--request",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        output, error = await process.communicate(request)
        assert process.returncode == 0, error.decode()
        return json.loads(output)

    results = await asyncio.gather(*(create() for _ in range(8)))
    assert sum(item["created"] for item in results) == 1
    assert all(item["asset"]["tags"] == ["complete"] for item in results)
    assert len(list((tmp_path / "stickers/qq/index").glob("*.json"))) == 1


async def test_rebuild_registration_and_repeated_cancel_keep_actual_owner(tmp_path):
    from yuki.sandbox.persistent import PersistentManager

    owner = PersistentManager(
        tmp_path / "manager",
        WorkspaceStore(tmp_path / "store"),
        "test",
        "",
        "",
        tmp_path / "home",
        testing=True,
    )
    release, finished = asyncio.Event(), asyncio.Event()

    async def blocked(args):
        await release.wait()
        finished.set()
        return {"assets": 0}

    owner._sticker_helper = blocked
    task = asyncio.create_task(owner.sticker_index({"command": "rebuild", "platform": "qq"}))
    await asyncio.sleep(0)
    closing = asyncio.create_task(owner.close())
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert not closing.done() and not task.done()
    release.set()
    await asyncio.gather(task, closing, return_exceptions=True)
    assert finished.is_set() and task.cancelled()


async def test_cancelling_close_still_drains_the_actual_file_thread(tmp_path):
    from yuki.sandbox.persistent import PersistentManager

    owner = PersistentManager(
        tmp_path / "manager",
        WorkspaceStore(tmp_path / "store"),
        "test",
        "",
        "",
        tmp_path / "home",
        testing=True,
    )
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    def blocked(*args):
        entered.set()
        release.wait()
        finished.set()
        return {"size": 0}

    owner.file_operation = blocked
    caller = asyncio.create_task(owner.file_request("workspace_media_read", {}, "close-cancel"))
    await asyncio.to_thread(entered.wait)
    closing = asyncio.create_task(owner.close())
    await asyncio.sleep(0)
    closing.cancel()
    await asyncio.sleep(0)
    closing.cancel()
    await asyncio.sleep(0)
    assert not closing.done() and not caller.done() and not finished.is_set()
    release.set()
    await asyncio.gather(caller, closing, return_exceptions=True)
    assert closing.cancelled() and finished.is_set()


async def test_long_index_rpc_is_not_a_seven_second_observation(tmp_path, socket_dir):
    from yuki.sandbox.client import SandboxClient
    from yuki.sandbox.persistent import PersistentManager

    owner = PersistentManager(
        tmp_path / "manager",
        WorkspaceStore(tmp_path / "store"),
        "test",
        "",
        "",
        tmp_path / "home",
        testing=True,
    )
    release = asyncio.Event()
    handlers = set()

    async def blocked(args):
        await release.wait()
        return {"assets": 0}

    owner._sticker_helper = blocked

    async def accept(reader, writer):
        current = asyncio.current_task()
        handlers.add(current)
        try:
            await owner.serve(reader, writer)
        finally:
            handlers.discard(current)

    socket = socket_dir / "manager.sock"
    server = await asyncio.start_unix_server(accept, str(socket))
    task = asyncio.create_task(
        SandboxClient(socket).execute(
            "sticker_index",
            {"command": "rebuild", "platform": "qq"},
            request_id="cold",
        )
    )
    try:
        await asyncio.sleep(7.05)
        assert not task.done()
        release.set()
        assert await task == {"assets": 0}
    finally:
        release.set()
        await asyncio.gather(task, *tuple(handlers), return_exceptions=True)
        server.close()
        await server.wait_closed()
        await owner.close()


async def test_shared_selection_reads_every_catalog_but_only_pictures(library):
    """A client that shows any catalog's pictures (the desktop) draws on all of them."""
    value, _bridge = library
    animation = gzip.compress(json.dumps({"v": "5", "layers": [], "w": 64, "h": 64}).encode())
    one = await seed_cached_sticker(value, picture("red"), platform="qq", tags=("开心",))
    both = await seed_cached_sticker(
        value, picture("blue"), platform="telegram", tags=("开心", "高兴")
    )
    await seed_cached_sticker(
        value, animation, platform="telegram", tags=("开心", "高兴", "大笑"), is_sticker=True
    )
    # 1: an empty own catalog is not the end of it.
    assert (await value.select("开心", platform="app", shared=True)) is not None
    # 3: the picture matching the most words wins, wherever it was collected.
    assert (await value.select("开心", "高兴", platform="app", shared=True)).id == both.id
    # 2: an animation file is not a picture the desktop shows.
    assert await value.select("大笑", platform="app", shared=True) is None
    # 4: a native platform keeps to its own catalog.
    assert (await value.select("开心", "高兴", platform="qq")).id == one.id
