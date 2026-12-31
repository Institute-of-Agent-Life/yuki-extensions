"""The part of upstream's semantic connection model that `yuki admin model semantic use` runs in the client.

Copied from Yuki 704dd0bb. The Host validates and stores the resulting document.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any

KEY_ALIAS = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
PROVIDER_IDS = ("jev", "tencent_jev", "aliyun_decision", "custom")
PRESET_ENDPOINTS = {
    "jev": "https://api.typesafe.ai/v1/systemone",
    "tencent_jev": "https://ai-gateway.edgeone.link/v1/systemone",
}
DEFAULT_KEY_ENV = {
    "jev": "SEMANTIC_PARTICIPATION_API_KEY",
    "tencent_jev": "YUKI_SEMANTIC_TENCENT_JEV_API_KEY",
    "aliyun_decision": "YUKI_SEMANTIC_ALIYUN_DECISION_API_KEY",
}
DEFAULT_TIMEOUT_SECONDS = 12.0
_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
_CONNECTION_FIELDS = {
    "provider",
    "endpoint",
    "api_key_env",
    "request_model",
    "response_model",
    "timeout_seconds",
}
_SECTION_FIELDS = {"route", "connections"}


class SemanticConfigError(ValueError):
    def __init__(self, category: str) -> None:
        self.category = category
        super().__init__(category)


def normalize_semantic_section(raw: Any) -> dict[str, Any] | None:
    """Return the public section, or None when the operator cleared it."""

    if raw is None or raw == {}:
        return None
    if not isinstance(raw, Mapping):
        raise SemanticConfigError("semantic_connection_invalid")
    if not set(raw).issubset(_SECTION_FIELDS):
        raise SemanticConfigError("semantic_connection_invalid")
    route = raw.get("route", "")
    if route is None:
        route = ""
    if not isinstance(route, str) or (route and _NAME.fullmatch(route) is None):
        raise SemanticConfigError("semantic_connection_invalid")
    connections = raw.get("connections", {})
    if connections is None:
        connections = {}
    if not isinstance(connections, Mapping):
        raise SemanticConfigError("semantic_connection_invalid")
    if route == "" and not connections:
        return None
    parsed: dict[str, dict[str, Any]] = {}
    for name, item in connections.items():
        if (
            not isinstance(name, str)
            or _NAME.fullmatch(name) is None
            or not isinstance(item, Mapping)
        ):
            raise SemanticConfigError("semantic_connection_invalid")
        parsed[name] = _normalize_connection(item)
    return {"route": route, "connections": parsed}


def semantic_use_document(
    document: Mapping[str, Any],
    *,
    provider: str,
    request_model: str,
    name: str | None = None,
    endpoint: str | None = None,
    response_model: str | None = None,
    timeout_seconds: float | None = None,
    key_env: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Replace one named connection and select it, leaving the chat catalog untouched."""

    if provider not in PROVIDER_IDS:
        raise SemanticConfigError("semantic_provider_unknown")
    connection_name = name or provider
    raw_connection: dict[str, Any] = {"provider": provider, "request_model": request_model}
    if endpoint:
        raw_connection["endpoint"] = endpoint
    if response_model:
        raw_connection["response_model"] = response_model
    if timeout_seconds is not None:
        raw_connection["timeout_seconds"] = timeout_seconds
    if key_env:
        raw_connection["api_key_env"] = key_env
    current = document.get("semantic_observation")
    connections: dict[str, Any] = {}
    if isinstance(current, Mapping) and isinstance(current.get("connections"), Mapping):
        connections = dict(current["connections"])
    connections[connection_name] = raw_connection
    section = normalize_semantic_section({"route": connection_name, "connections": connections})
    if section is None or connection_name not in section["connections"]:
        raise SemanticConfigError("semantic_connection_invalid")
    updated = dict(document)
    updated["semantic_observation"] = section
    return updated, section["connections"][connection_name]["api_key_env"]


def _normalize_connection(item: Mapping[str, Any]) -> dict[str, Any]:
    if not set(item).issubset(_CONNECTION_FIELDS):
        raise SemanticConfigError("semantic_connection_invalid")
    provider = item.get("provider")
    if provider not in PROVIDER_IDS:
        raise SemanticConfigError("semantic_provider_unknown")
    request_model = item.get("request_model")
    if not isinstance(request_model, str) or not request_model.strip():
        raise SemanticConfigError("semantic_request_model_required")
    response_model = item.get("response_model", request_model)
    if response_model is None or response_model == "":
        response_model = request_model
    if not isinstance(response_model, str) or not response_model.strip():
        raise SemanticConfigError("semantic_connection_invalid")
    endpoint = item.get("endpoint")
    if endpoint is None or (isinstance(endpoint, str) and not endpoint.strip()):
        endpoint = PRESET_ENDPOINTS.get(provider)
        if endpoint is None:
            raise SemanticConfigError("semantic_endpoint_required")
    elif not isinstance(endpoint, str):
        raise SemanticConfigError("semantic_connection_invalid")
    key_env = item.get("api_key_env")
    if key_env is None or key_env == "":
        key_env = DEFAULT_KEY_ENV.get(provider)
        if key_env is None:
            raise SemanticConfigError("semantic_key_env_required")
    if not isinstance(key_env, str) or KEY_ALIAS.fullmatch(key_env) is None:
        raise SemanticConfigError("semantic_connection_invalid")
    timeout = item.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise SemanticConfigError("semantic_timeout_invalid")
    timeout_seconds = float(timeout)
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise SemanticConfigError("semantic_timeout_invalid")
    return {
        "provider": provider,
        "endpoint": endpoint,
        "api_key_env": key_env,
        "request_model": request_model,
        "response_model": response_model,
        "timeout_seconds": timeout_seconds,
    }
