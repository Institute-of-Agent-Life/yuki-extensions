"""Original event identity and recovery checks against an installed subscription consumer."""

import asyncio
from io import BytesIO
import json
from pathlib import Path
import sys


def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "subprocess.Popen"):
        raise RuntimeError("offline only")


sys.addaudithook(offline)
base = Path(sys.argv[1])
sys.path[:0] = [str(base / "src"), str(base / "plugins/subscription-monitor")]
from subscription_import import MIGRATION, digest, resume
from subscription_monitor.config import load_config
from subscription_monitor.polling import FeedPoller, STATE_NAMESPACE, OBSERVED_NAMESPACE
from yuki_plugin_sdk.results import PluginResult
from yuki_plugin_sdk.testing import FakePluginContext


async def main():
    target = dict(target_type="private", target_id="p", conversation_id="c")
    url = "https://feeds.example.org/updates"
    ctx = FakePluginContext("subscription-monitor")
    await ctx.config.set("subscriptions", [dict(id="news", url=url, targets=[target])])
    config = await load_config(ctx)
    sub, = config.subscriptions
    ids = ("old", "new")
    key = "feed:news:" + digest(["json_feed", url, "new", target])
    request = dict(event_key=key, external_source="subscription_feed", event_type="subscription_update",
                   target=target, occurred_at="2026-01-01T00:00:00Z", summary="fixture", ask_agent=True,
                   agent_intent="fixture", payload=dict(subscription_id="news", entry={"id": "new"}))
    row = dict(url=url, initialized=True, seen={digest([url, i]): True for i in ids}, kind="json_feed",
               receipts=[], pending=[request], publishing=key, cursor=None)
    permitted, confirmed = False, False
    lookups = []

    async def authorized(current):
        return permitted and current == sub

    async def lookup(original):
        assert original == request
        lookups.append(original["event_key"])
        if confirmed:
            return {"request": request, "notification_id": "prior"}

    async def load(data=row, ending=b"\n"):
        snapshot = json.dumps(dict(schema=1, subscriptions={"news": data})).encode() + ending
        return await resume(ctx.storage, sub, BytesIO(snapshot), ids, authorized=authorized, lookup=lookup)

    async def deny(*args):
        try:
            await load(*args)
        except (ValueError, PermissionError):
            return
        raise AssertionError("unsafe import")

    await deny()
    permitted = True
    await deny(dict(row, url=url + "/changed"))
    await deny(dict(row, seen={}))
    await deny(row, b"")
    assert not lookups
    await deny()
    assert lookups == [key]
    assert not await ctx.storage.list(STATE_NAMESPACE)
    assert not await ctx.storage.list(MIGRATION)
    confirmed = True
    receipt = await load()
    assert receipt["receipts"] == {key: "prior"}

    async def request_feed(*args, **kwargs):
        return PluginResult(data={"status_code": 200, "body": json.dumps({
            "version": "https://jsonfeed.org/version/1.1",
            "items": [dict(id=i, content_text="historical") for i in ids]})})

    ctx.http.request = request_feed
    await FeedPoller(ctx, asyncio.Event()).poll(sub.id, config)
    saved = {k: await ctx.storage.list(k) for k in (STATE_NAMESPACE, MIGRATION, OBSERVED_NAMESPACE)}
    assert len(saved[OBSERVED_NAMESPACE]) == 2
    ctx.storage = type(ctx.storage)()
    for namespace, rows in json.loads(json.dumps(saved)).items():
        for name, value in rows.items():
            await ctx.storage.set(namespace, name, value)
    assert await load() == receipt
    assert await ctx.storage.list(STATE_NAMESPACE) == saved[STATE_NAMESPACE]
    permitted = False
    await deny()
    assert lookups == [key] * 3
    assert not ctx.notifications.published
    print(json.dumps(dict(recovered=receipt, lookups=lookups, notifications=0, fixture="offline SDK services")))


asyncio.run(main())
