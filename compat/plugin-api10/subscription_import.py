"""Offline bridge from the alpha.6 state.jsonl to an API 10 subscription.

Read an immutable copy provided by the owner after stopping the previous writer.
Leave polling disabled until resume() confirms the original grant and all effects.
"""

import hashlib
import json

from subscription_delivery import checkpoint
from subscription_monitor.polling import STATE_NAMESPACE
from yuki_plugin_sdk.models import PublishNotificationRequest

MIGRATION = "subscription_import_v1"


def read_journal(stream, sid):
    used = 0
    last = None
    limit = 100 * 1024 * 1024
    while line := stream.readline(limit - used + 1):
        used += len(line)
        if used > limit or not line.endswith(b"\n"):
            raise ValueError("incomplete or oversized subscription journal")
        if line == b"\n":
            continue
        record = json.loads(line)
        if type(record["schema"]) is not int or record["schema"] != 1 or not isinstance(record["subscriptions"], dict):
            raise ValueError("unsupported subscription journal")
        last = record["subscriptions"].get(sid)
    if not last or last.get("initialized") is not True or not last.get("seen"):
        raise ValueError("no verified feed cursor")
    return last


def digest(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


async def resume(storage, subscription, stream, original_ids, *, authorized, lookup):
    """Return a timer permit only for this source and configuration. Never send from the importer."""
    sid = subscription.id
    row = read_journal(stream, sid)
    if not subscription.enabled or row["url"] != subscription.url or not await authorized(subscription):
        raise PermissionError("source no longer authorized")
    pending = list(row["pending"])
    receipts = {}
    keys = set()

    def verify(request):
        parsed = PublishNotificationRequest.model_validate(request)
        entry = request["payload"]["entry"]["id"]
        key = "feed:" + sid + ":" + digest([row["kind"], row["url"], entry, request["target"]])
        if (not isinstance(entry, str) or digest([row["url"], entry]) not in row["seen"]
                or key != parsed.event_key or key in keys or parsed.payload.get("subscription_id") != sid
                or parsed.target not in subscription.targets or parsed.external_source != "subscription_feed"
                or parsed.event_type != "subscription_update"):
            raise ValueError("unverified subscription publication")
        keys.add(key)
        return key

    for item in row["receipts"]:
        key = verify(item["request"])
        publication = item["publication"]
        if not publication.get("notification_id") or not publication.get("source_event_id"):
            raise ValueError("incomplete original receipt")
        receipts[key] = publication["notification_id"]
    for request in pending:
        verify(request)
    publishing = row.get("publishing")
    if publishing is not None:
        if not pending or pending[0]["event_key"] != publishing:
            raise ValueError("missing original request")
        # Only the Host can attest the exact original request succeeded. Unknown stays fenced.
        result = await lookup(pending[0])
        if not result or result["request"] != pending[0] or not result.get("notification_id"):
            raise ValueError("unsettled original publication")
        receipts[publishing] = result["notification_id"]
        pending.pop(0)

    state = checkpoint(subscription, dict(row, publishing=None, pending=pending), original_ids)
    value = state.model_dump(mode="json")
    stamp = {"source": digest(row), "checkpoint": digest(value), "receipts": receipts,
             "cursor": row.get("cursor"), "observations": len(row["seen"])}
    previous = await storage.get(MIGRATION, sid)
    current = await storage.get(STATE_NAMESPACE, sid)
    if previous is None:
        if current is not None or not await storage.compare_and_set(MIGRATION, sid, None, stamp):
            raise ValueError("conflicting existing subscription")
    elif current is None:
        raise ValueError("missing installed feed, require owner reconciliation")
    elif previous != stamp:
        raise ValueError("changed migration source")
    if current is None:
        if not await storage.compare_and_set(STATE_NAMESPACE, sid, None, value):
            raise ValueError("competing subscription writer")
    elif current.get("url") != state.url:
        raise ValueError("changed installed feed")
    if not await authorized(subscription):
        raise PermissionError("grant changed during migration")
    return stamp
