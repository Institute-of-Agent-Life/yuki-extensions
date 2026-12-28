"""Offline search route check for yuki.toml and model_profiles.toml. Never opens a client."""
import argparse
import json
import os
from pathlib import Path
import tomllib

UNAVAILABLE = "search_unavailable"
PROTOCOLS = {"responses", "openai_responses", "anthropic_messages", "gemini"}


def _mapping(value):
    if not isinstance(value, dict):
        raise ValueError(UNAVAILABLE)
    return value


def _capable(profile, keys, *, owner=False):
    profile = _mapping(profile)
    protocol = profile.get("protocol")
    declared = profile.get("capabilities", [])
    native = profile.get("native_web_search") is True if owner else (
        isinstance(declared, list) and "native_web_search" in declared)
    alias = profile.get("key_env" if owner else "api_key_env")
    if (not isinstance(protocol, str) or protocol not in PROTOCOLS or not native
            or not isinstance(alias, str) or not alias or "tavily" in alias.lower()
            or not keys.get(alias, "").strip()):
        raise ValueError(UNAVAILABLE)
    return protocol


def preflight(document, env, route="chat_agent"):
    """Check one effective route without exposing an endpoint, model, key alias or value."""
    config = _mapping(document)
    search = _mapping(config.get("search", {}))
    if config.get("search_backend", env.get("WEB_SEARCH_BACKEND", "model")) != "model":
        raise ValueError(UNAVAILABLE)
    if search.get("mode", "native") != "native":
        raise ValueError(UNAVAILABLE)
    if "profiles" not in config:
        if search.get("strategy") != "bridge":
            raise ValueError(UNAVAILABLE)
        protocol = _capable(search.get("connection"), env, owner=True)
        return {"mode": "bridge", "protocol": protocol}
    profiles = _mapping(config["profiles"])
    name = _mapping(config.get("routes")).get(route)
    if not isinstance(name, str):
        raise ValueError(UNAVAILABLE)
    profile = _mapping(profiles.get(name))
    target = profile.get("search_connection", config.get("search_connection"))
    mode = profile.get("search_mode", "bridge" if target else "native")
    if mode not in ("native", "both", "bridge", "external"):
        raise ValueError(UNAVAILABLE)
    if mode in ("native", "both"):
        inline = _capable(profile, env)
        if mode == "native":
            return {"mode": mode, "protocol": inline}
    if mode == "external" and target is None:
        raise ValueError(UNAVAILABLE)
    if target is not None and not isinstance(target, str):
        raise ValueError(UNAVAILABLE)
    protocol = _capable(profiles.get(target) if target is not None else profile, env)
    result = {"mode": "bridge", "protocol": protocol}
    if mode == "both":
        result.update(mode="both", inline_protocol=inline)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--route", default="chat_agent")
    options = parser.parse_args()
    try:
        print(json.dumps(preflight(tomllib.loads(options.file.read_text("utf-8")), os.environ, options.route)))
    except (ValueError, OSError):
        print(json.dumps(dict(error=UNAVAILABLE, message="原生搜尋不可用，未發出請求。"), ensure_ascii=False))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
