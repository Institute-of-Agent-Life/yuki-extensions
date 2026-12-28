"""One isolated batch, each fault must point to its original owner."""
from copy import deepcopy
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ci/v4"))
from case_kit import held_slot
from owner_handoff import OWNERS, compare


def run(root, output):
    if not __debug__:
        raise RuntimeError("acceptance needs assertions")
    slot = held_slot(root, "EXT-041")
    first, second = "EXT-053", "EXT-066"
    cut = "test-watermark"
    source = {}
    for owner in OWNERS:
        statuses = ["paid", "unknown", "pending_cleanup", "forgotten", "retired", "new"]
        if owner in ("EXT-060", "EXT-074"):
            statuses = ["retired"]
        source[owner] = dict(owner=owner, version="1", watermark=cut, snapshot="snapshot-" + owner,
                             installed=True, records=[dict(key=f"{owner}-{status}", status=status,
                                                            effect=f"effect-{owner}-{status}")
                                                      for status in statuses])
    original = deepcopy(source)
    candidate = deepcopy(source)
    result = compare(source, candidate, cut)
    assert result["ready"] and source == original == candidate
    assert result["owners"][first]["counts"]["unknown"] == 1

    def reject(name, change, expected):
        candidate = deepcopy(source)
        change(candidate)
        before = deepcopy(candidate)
        report = compare(source, candidate, cut)
        assert candidate == before and source == original
        assert not report["ready"]
        for owner, code in expected:
            assert code in report["owners"][owner]["errors"], name
        failures[name] = expected

    def swap(batch):
        batch[first]["snapshot"], batch[second]["snapshot"] = batch[second]["snapshot"], batch[first]["snapshot"]

    def duplicate(batch):
        batch[second]["records"][0]["effect"] = batch[first]["records"][0]["effect"]

    failures = {}
    reject("missing volume", lambda b: b.pop(first), [(first, "missing_owner")])
    reject("wrong cut", lambda b: b[first].update(watermark="another"), [(first, "watermark")])
    reject("source version", lambda b: b[first].pop("version"), [(first, "version")])
    reject("owner", lambda b: b[first].pop("owner"), [(first, "identity")])
    reject("swapped snapshots", swap, [(first, "snapshot"), (second, "snapshot")])
    reject("unknown omitted", lambda b: b[first]["records"].pop(1), [(first, "missing_key")])
    reject("original key", lambda b: b[first]["records"][0].pop("key"), [(first, "invalid_key")])
    reject("effect claimed twice", duplicate, [(first, "duplicate_effect"), (second, "duplicate_effect")])
    reject("forgotten revived", lambda b: b[first]["records"][3].update(status="new"),
           [(first, "forgotten_revived")])
    reject("retired revived", lambda b: b["EXT-074"]["records"][0].update(status="new"),
           [("EXT-074", "retired_revived")])
    reject("redirected reference", lambda b: b[first]["records"][0].update(target="other"),
           [(first, "record_difference")])
    optional = deepcopy(source)
    optional[first].update(installed=False, records=[])
    partial = deepcopy(optional)
    partial.pop(first)
    assert compare(optional, partial, cut)["ready"]
    assert not compare({}, {}, cut)["ready"]
    return "extension-import-diff.json", dict(slot=slot, scope="synthetic owner snapshots", checks=failures,
                                               reconciliation=result, live_cutover="pending")
