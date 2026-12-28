"""Run only on the owner's read-only trace export. Keep original identity and expiry."""
from collections import Counter
from datetime import timezone

from timeline import project


def import_page(timeline, page, now):
    if page is None:
        return {"missing": 1, "effect": "unknown"}
    if page.get("schema") != "yuki.trace.export/1":
        raise ValueError("unsupported trace export")
    counts = Counter()
    with timeline.db:
        for item in page["page"]["items"]:
            if not item.get("expires_at"):
                raise ValueError("missing original expiry")
            row = project(item, timeline.days)
            counts[timeline.store(row, now)] += 1
        counts["cleared"] = timeline.db.execute(
            "DELETE FROM trace WHERE expires<=?", (now.astimezone(timezone.utc).isoformat(),)).rowcount
    return dict(counts, effect="unknown")
