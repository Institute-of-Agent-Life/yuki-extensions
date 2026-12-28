"""Protocol 5 handshake, capability snapshot and native receipt projection.

The authenticated device and connection epoch come from the Host. The Connector
cannot create a grant or change ownership by declaring a capability.
"""
from dataclasses import dataclass
from typing import Any

MIN_CONNECTOR_PROTOCOL = CONNECTOR_PROTOCOL = 5


@dataclass(frozen=True)
class Instance:
    local_id: str
    driver: str
    label: str
    capabilities: frozenset[str]
    owners: frozenset[str]
    models: tuple[str, ...]


@dataclass(frozen=True)
class Catalog:
    device: str
    instances: tuple[Instance, ...]
    device_version: str | None
    receive_files: bool
    fetch_files: bool
    full_access: bool

    @classmethod
    def parse(cls, device: str, frame: dict[str, Any], *, hello: bool) -> "Catalog":
        if frame.get("type") != ("hello" if hello else "catalog"):
            raise ValueError("invalid_connector_message")
        if hello:
            protocol = frame.get("protocol_version")
            if type(protocol) is not int or not MIN_CONNECTOR_PROTOCOL <= protocol <= CONNECTOR_PROTOCOL:
                raise ValueError("unsupported_connector_protocol")
        if not device or frame.get("device_id", device) != device:
            raise ValueError("external_agent_device_mismatch")
        caps = frame.get("device_capabilities", {})
        entries = frame.get("instances")
        if not isinstance(caps, dict) or not isinstance(entries, list) or len(entries) > 4096:
            raise ValueError("invalid_connector_catalog")
        indexed = {}
        for item in entries:
            ident = item.get("id") if isinstance(item, dict) else None
            if not isinstance(ident, str) or not ident or len(ident) > 1024 or ident in indexed:
                raise ValueError("invalid_connector_catalog")
            driver, label = item.get("driver", ""), item.get("label", "")
            if not isinstance(driver, str) or not isinstance(label, str):
                raise ValueError("invalid_connector_catalog")
            indexed[ident] = Instance(ident, driver, label, frozenset(_strings(item, "capabilities")),
                                      frozenset(_strings(item, "owners")), _strings(item, "models"))
        version = caps.get("version")
        return cls(device, tuple(indexed.values()), version if isinstance(version, str) and version else None,
                   caps.get("receive_files") is True, caps.get("fetch_files") is True,
                   caps.get("full_access") is True)


def _strings(item, key):
    values = item.get(key, [])
    if not isinstance(values, list) or not all(isinstance(v, str) and v for v in values):
        raise ValueError("invalid_connector_catalog")
    return tuple(values)


def without_file_copies(event: dict[str, Any]) -> dict[str, Any]:
    """Keep the original native time and every edit with no other source of its text."""
    payload = event.get("payload")
    native = payload.get("native") if isinstance(payload, dict) else None
    if not isinstance(native, dict) or not native.get("rawInput"):
        return event
    blocks = native.get("content")
    if not isinstance(blocks, list):
        return event
    projected = []
    for block in blocks:
        if isinstance(block, dict) and block.get("type") == "diff":
            block = {k: v for k, v in block.items() if k not in ("oldText", "newText")}
        projected.append(block)
    return {**event, "payload": {**payload, "native": {**native, "content": projected}}}
