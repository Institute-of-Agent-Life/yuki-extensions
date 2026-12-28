"""Exercise the installed monitor with isolated SDK storage, HTTP and notification fixtures."""
import asyncio
from datetime import timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import sys
from types import SimpleNamespace


def offline(event, _args):
    if event in ("socket.getaddrinfo", "socket.connect", "subprocess.Popen"):
        raise RuntimeError("live transport forbidden")


sys.addaudithook(offline)
base = Path(sys.argv[1])
sys.path[:0] = [str(base / "src"), str(base / "plugins/subscription-monitor")]
from subscription_delivery import FeedHttp, FeedNotifications, display_time, install_checkpoint, notification_entry
from subscription_monitor.config import load_config
from subscription_monitor.polling import FeedPoller, OBSERVED_NAMESPACE, STATE_NAMESPACE
from yuki_plugin_sdk.results import PluginResult
from yuki_plugin_sdk.testing import FakePluginContext


async def refused(action, error=PermissionError):
    try:
        await action
    except error:
        return
    raise AssertionError("expected refusal")


async def main():
    ctx = FakePluginContext("subscription-monitor")
    target = dict(target_type="private", target_id="p", conversation_id="c")
    url = "https://feeds.example.org/updates"
    rows = [dict(id=name, url=url, targets=[target]) for name in ("alpha", "beta")]
    await ctx.config.set("subscriptions", rows)
    original = ctx.notifications
    config = await load_config(ctx)
    sub, second = config.subscriptions
    await original.grant_target(sub.targets[0], bot_user_id="fixture")
    accepted = {}
    sent = original.publish
    attempts = []
    stop = asyncio.Event()

    async def subscriptions():
        return (await load_config(ctx)).subscriptions

    async def publish(request):
        key = request.event_key
        attempts.append(key)
        if key in accepted:
            assert request == accepted[key][0]
            return accepted[key][1].model_copy(update={"deduplicated": True})
        accepted[key] = (request, await sent(request))
        if len(accepted) == 1:
            raise ConnectionError("ack lost")
        return accepted[key][1]

    original.publish = publish
    ctx.notifications = FeedNotifications(original, subscriptions, lambda: not stop.is_set())
    items = [dict(id="old", content_text="baseline")]
    accesses = []

    async def request(method, source, *, headers):
        accesses.append(source)
        assert method == "GET" and source == url
        return PluginResult(data={"status_code": 200, "body": json.dumps({
            "version": "https://jsonfeed.org/version/1.1", "items": items})})

    ctx.http.request = request
    ctx.http = FeedHttp(ctx.http, subscriptions)
    for private in ("http://127.0.0.1/feed", "http://[::1]/", "https://other.example.org/source"):
        await refused(ctx.http.request("GET", private, headers={}))
    assert not accesses
    poller = FeedPoller(ctx, stop)
    await poller.poll(sub.id, config)
    assert not original.published and len(await ctx.storage.list(OBSERVED_NAMESPACE)) == 1
    legacy = sha256(json.dumps([url, "old"], separators=(",", ":")).encode()).hexdigest()
    checkpoint = dict(url=url, kind="json_feed", initialized=True, pending=[], seen={legacy: True})
    for bad in ({**checkpoint, "publishing": "unsettled"}, {**checkpoint, "seen": {}}):
        await refused(install_checkpoint(ctx.storage, second, bad, ["old"]), ValueError)
    await install_checkpoint(ctx.storage, second, checkpoint, ["old"])
    await refused(install_checkpoint(ctx.storage, second, checkpoint, ["old"]), ValueError)

    async def due(ident):
        state = await ctx.storage.get(STATE_NAMESPACE, ident)
        await ctx.storage.set(STATE_NAMESPACE, ident, {**state, "next_poll_at": None})

    entry = dict(id="new", url="https://feeds.example.org/new", content_text="Release",
                 date_published="2026-07-01T18:00:00Z")
    items.extend([entry, entry])
    await due(sub.id)
    await refused(poller.poll(sub.id, config), ConnectionError)
    _, before = await poller.load_state(sub.id)
    pending, = before.pending
    assert attempts == [pending.event_key] and pending.ask_agent and not pending.text
    assert pending.payload["entry"]["url"] in pending.summary
    # Reload both namespaces from their serialized checkpoint in a fresh service.
    file = base.parent / "state.json"
    file.write_text(json.dumps({s: await ctx.storage.list(s) for s in (STATE_NAMESPACE, OBSERVED_NAMESPACE)}))
    ctx.storage = type(ctx.storage)()
    for namespace, values in json.loads(file.read_bytes()).items():
        for key, value in values.items():
            await ctx.storage.set(namespace, key, value)
    poller = FeedPoller(ctx, stop)
    await original.revoke_target(sub.targets[0])
    await refused(poller.poll(sub.id, config))
    assert attempts == [pending.event_key]
    assert (await poller.load_state(sub.id))[1] == before
    await original.grant_target(sub.targets[0], bot_user_id="fixture")
    await poller.poll(sub.id, config)
    assert attempts == [pending.event_key] * 2 and len(original.published) == 1
    await poller.poll(second.id, config)
    assert len(original.published) == 2
    assert len(set(attempts)) == 2
    stop.set()
    await refused(ctx.notifications.publish(pending))
    stop.clear()
    for sub in config.subscriptions:
        await due(sub.id)
        await poller.poll(sub.id, config)
    assert len(attempts) == 3
    local = display_time(pending, timezone(timedelta(hours=8)))
    assert local == "2026-07-02T02:00:00+08:00"
    entries = [SimpleNamespace(**{**target, **change}, enabled=True, online=online) for change, online in (
        ({}, False), ({"target_id": "other"}, True), ({"target_type": "group"}, True),
        ({"conversation_id": "authorized-backup"}, True))]
    assert notification_entry(pending.target, entries).conversation_id == "authorized-backup"
    entries[0].online = True
    assert notification_entry(pending.target, entries).conversation_id == "c"
    assert len(original.published) == 2
    print(json.dumps(dict(host="offline SDK services", attempted_keys=attempts, accepted_keys=sorted(accepted),
                          local_time=local, actual_deliveries=0, revocation_preserved_pending=True,
                          migrated_cursor="json_feed", baseline_notifications=0, feed_fetches=len(accesses))))


asyncio.run(main())
