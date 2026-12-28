"""Adapter for the API 10 feed poller. The Host owns grants, transport and delivery receipts."""
import hashlib
import ipaddress
import json
from urllib.parse import urlsplit

from subscription_monitor.polling import FeedState, MAX_SEEN, STATE_NAMESPACE
from yuki_plugin_sdk.models import PublishNotificationRequest


def checkpoint(subscription, row, original_ids):
    """Convert an offline, reconciled alpha.6 checkpoint. Never clear an unknown publication."""
    if row["url"] != subscription.url or row["kind"] not in {"xml_feed", "json_feed"}:
        raise ValueError("wrong subscription source")
    if row.get("publishing") is not None:
        raise ValueError("reconcile original publication first")
    url = row["url"]
    seen = {}
    for original in original_ids:
        if not isinstance(original, str) or not original or len(original) > 1024 or original != original.strip():
            raise ValueError("missing canonical source ID")
        old = json.dumps([url, original], ensure_ascii=False, separators=(",", ":")).encode()
        seen[hashlib.sha256(old).hexdigest()] = hashlib.sha256(f"{url}\n{original}".encode()).hexdigest()
    if set(seen) != set(row["seen"]) or not all(value is True for value in row["seen"].values()):
        raise ValueError("unresolved historical feed identities")
    pending = tuple(PublishNotificationRequest.model_validate(item) for item in row["pending"])
    for item in pending:
        if (item.target not in subscription.targets or item.payload.get("subscription_id") != subscription.id
                or not item.event_key.startswith("feed:" + subscription.id + ":")):
            raise ValueError("original subscription target required")
    validators = row.get("http_validators", {})
    return FeedState(url=url, initialized=row["initialized"], pending=pending, unmarked=tuple(seen.values()),
                     seen=tuple(seen.values())[-MAX_SEEN:], etag=validators.get("etag") or "",
                     last_modified=validators.get("last_modified") or "")


async def install_checkpoint(storage, subscription, row, original_ids):
    state = checkpoint(subscription, row, original_ids)
    installed = await storage.compare_and_set(STATE_NAMESPACE, subscription.id, None, state.model_dump(mode="json"))
    if not installed:
        raise ValueError("checkpoint already exists")


class FeedHttp:
    """Bind fetches to current configured feeds. DNS and redirect checks remain in Host HTTP."""

    def __init__(self, host, subscriptions):
        self.host = host
        self.subscriptions = subscriptions

    async def request(self, method, url, *, headers):
        parts = urlsplit(url)
        name = (parts.hostname or "").rstrip(".").lower()
        if (method != "GET" or parts.scheme not in {"http", "https"} or not name or parts.username is not None
                or parts.password is not None or name == "localhost" or name.endswith((".localhost", ".local"))
                or not any(sub.enabled and sub.url == url for sub in await self.subscriptions())):
            raise PermissionError("feed outside configured scope")
        try:
            ip = ipaddress.ip_address(name)
        except ValueError:
            if "." not in name:
                raise PermissionError("private feed") from None
        else:
            if not ip.is_global or ip.is_multicast:
                raise PermissionError("private feed")
        return await self.host.request(method, url, headers=headers)


class FeedNotifications:
    """Recheck the grant before handing the original request to the idempotent Host facade."""

    def __init__(self, host, subscriptions, enabled):
        self.host = host
        self.subscriptions = subscriptions
        self.enabled = enabled

    async def publish(self, request):
        sid = request.payload.get("subscription_id")
        subscription = next((s for s in await self.subscriptions() if s.id == sid), None)
        if (not subscription or not subscription.enabled or request.target not in subscription.targets
                or request.external_source != "subscription_feed" or request.event_type != "subscription_update"
                or not request.event_key.startswith(f"feed:{sid}:")):
            raise PermissionError("subscription target no longer authorized")
        grants = await self.host.list_grants()
        target = request.target
        if not any(g.enabled and (g.target_type, g.target_id, g.conversation_id)
                   == (target.target_type, target.target_id, target.conversation_id) for g in grants):
            raise PermissionError("missing notification grant")
        if not self.enabled():
            raise PermissionError("polling stopped")
        return await self.host.publish(request)

    async def status(self):
        return await self.host.status()

    async def grant_target(self, target, *, bot_user_id):
        return await self.host.grant_target(target, bot_user_id=bot_user_id)

    async def list_grants(self):
        return await self.host.list_grants()

    async def revoke_target(self, target):
        return await self.host.revoke_target(target)


def notification_entry(target, entries):
    """Resolve a queued event once. The Host retains the original target on the publication."""
    eligible = [e for e in entries if e.enabled and e.online and e.target_type == target.target_type
                and e.target_id == target.target_id]
    for entry in eligible:
        if entry.conversation_id == target.conversation_id:
            return entry
    if target.target_type == "private" and eligible:
        return eligible[0]
    raise PermissionError("no authorized entry for this recipient")


def display_time(request, timezone):
    if request.occurred_at.tzinfo is None:
        raise ValueError("missing timestamp offset")
    return request.occurred_at.astimezone(timezone).isoformat()
