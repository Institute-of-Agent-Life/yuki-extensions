"""Drawing in the media plugin, and the sticker collection on the original Manager and its real index."""
import json
import sys

# Upstream 4.2.1's own test files, copied unchanged, and the ones whose fixtures are fitted to this plugin.
UNCHANGED = ("test_sticker_cache_open_race", "test_sticker_file_facts", "test_sticker_active_index",
             "test_sticker_search_terms", "test_emoji_media_facts")
FITTED = ("test_sticker_library", "test_sticker_catalog_edits", "test_sticker_deletion", "test_emoji_chain_repairs")
# Its check that a repeat buys no description is the Host's, so upstream's test is not answered here.
ALTERED = {"tests/unit/test_sticker_library.py::test_native_repeat_updates_only_real_sticker_fact"}
# The Host buys a description and hands it over, so upstream's test asks the bridge for the same outcome.
LATE = "test_late_description_does_not_recreate_deleted_metadata"
REWRITTEN = {f"tests/unit/test_sticker_deletion.py::{LATE}": f"tests/test_sticker_bridge.py::{LATE}"}


def run(root, output):
    sys.path[:0] = [str(root / "tests/peers"), str(root / "ci/v4")]
    from drawing_host import installed
    from environment_consumer import BRIDGE, STICKERS, exercise

    suites = [f"tests/unit/{name}.py" for name in (*UNCHANGED, *FITTED)]
    bridge = "tests/test_sticker_bridge.py"
    name, result = exercise(root, "EXT-032", "sticker-collection.json", [bridge, *suites],
                            [*STICKERS, *BRIDGE, *suites],
                            ["a still picture of an animated sticker"], sdk=True, pictures=True,
                            answers={suite: ALTERED for suite in suites}, also=REWRITTEN)
    witness = result.pop("witness")
    (output / name).write_text(json.dumps(result, ensure_ascii=False))
    return "drawing-receipts.json", dict(installed(root, "EXT-032"), witness=witness)
