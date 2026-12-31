"""The parts of upstream 4.2.1's tests/unit/test_emoji_chain_repairs.py whose modules this plugin carries."""

import gzip
import io
import json
import threading
from pathlib import Path

from yuki.emoji.media import media_facts
from yuki.workspace.artifact_lock import ArtifactLockBusy, ArtifactRootLock


def test_tgs_sniff_reads_top_level_fields_and_stops_before_a_huge_string() -> None:
    prefix = b'{"w":32,"h":48,"v":"5.5.2","layers":[1],'
    filler = b'"unused":"' + (b"x" * 8_000_000) + b'"}'
    blob = gzip.compress(prefix + filler)

    class Limited(io.BytesIO):
        bytes_read = 0

        def read(self, size: int = -1) -> bytes:  # type: ignore[override]
            if size < 0 or self.bytes_read + size > 8192:
                raise AssertionError("sniff kept reading after the header")
            content = super().read(size)
            self.bytes_read += len(content)
            return content

    facts = media_facts(Limited(blob))
    assert facts is not None
    assert facts["image_format"] == "TGS"
    assert facts["width"] == 32 and facts["height"] == 48


def test_nested_tgs_names_do_not_count() -> None:
    payload = json.dumps({"meta": {"v": "no", "layers": [1], "w": 9, "h": 9}}).encode()
    assert media_facts(io.BytesIO(gzip.compress(payload))) is None


def test_damaged_tgs_tail_keeps_a_recognized_prefix() -> None:
    payload = b'{"v":"5.5.2","layers":[],"w":8,"h":8,"rest":"' + (b"y" * 1000)
    raw = gzip.compress(payload + b'"}')
    damaged = raw[:-8] + b"bad-tail"
    facts = media_facts(io.BytesIO(damaged))
    assert facts is not None and facts["image_format"] == "TGS"


def test_shared_artifact_lock_allows_parallel_holders_and_blocks_cleanup(tmp_path: Path) -> None:
    lock = ArtifactRootLock(tmp_path)
    first = lock.acquire(exclusive=False)
    entered = threading.Event()
    release = threading.Event()

    def second() -> None:
        held = lock.acquire(exclusive=False)
        entered.set()
        assert release.wait(5)
        lock.release(held)

    worker = threading.Thread(target=second)
    worker.start()
    assert entered.wait(5)
    try:
        lock.acquire(exclusive=True, wait=False)
    except ArtifactLockBusy:
        blocked = True
    else:
        blocked = False
    assert blocked
    release.set()
    worker.join(5)
    lock.release(first)
    exclusive = lock.acquire(exclusive=True, wait=False)
    lock.release(exclusive)
