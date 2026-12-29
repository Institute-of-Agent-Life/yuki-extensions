"""Single-purpose model edits on a versioned Host document. Storage never receives raw private text."""
from copy import deepcopy
from urllib.parse import urlsplit

TASKS = {"chat_agent", "memory_self_reflection", "memory_dream", "plugin_agent_session", "image_generation"}


class Models:
    def __init__(self, host):
        self.host = host

    def _view(self, session, *, writing=False):
        ctx = self.host.principal(session)
        if ctx.get("revoked") or not ctx["private"] or not ctx["operator"]:
            raise PermissionError("private operator session required")
        if writing and not ctx["original"]:
            raise PermissionError("private original required")
        return ctx, self.host.model_snapshot(ctx)

    def inventory(self, session):
        _, doc = self._view(session)
        public = ("model", "image_edit_model", "provider", "reasoning_effort", "subscription",
                  "capabilities", "configured", "connect_timeout", "options")
        return {"revision": doc["revision"], "profiles": {
            key: {k: v for k, v in profile.items() if k in public}
            for key, profile in doc["profiles"].items()},
            "routes": {k: list(v) for k, v in doc["routes"].items() if k in TASKS}}

    def discover(self, session, profile):
        ctx, doc = self._view(session)
        if profile not in doc["profiles"]:
            raise KeyError("unknown profile")
        # Only the selected installation's discovery endpoint can be queried.
        return self.host.discover_ids(ctx, profile, doc["revision"])

    def usage(self, session, profile):
        ctx, doc = self._view(session)
        if profile not in doc["profiles"]:
            raise KeyError("unknown profile")
        raw = self.host.account_usage(ctx, profile)
        return {k: v for k, v in raw.items() if k in ("weekly", "quota", "physical_attempt", "unknown", "subscription")}

    def apply(self, session, revision, operation, *, task, chain, destination=None,
              preset=None, endpoint=None, model=None, source_event=None, effort=None):
        ctx, original = self._view(session, writing=True)
        if revision != original["revision"]:
            raise ValueError("version_conflict")
        if task not in TASKS or not isinstance(chain, list) or not chain or len(chain) != len(set(chain)):
            raise ValueError("supply one active purpose and an explicit chain")
        doc = deepcopy(original)
        profiles = doc["profiles"]
        if any(v is not None for v in (preset, endpoint, model, source_event, effort)):
            if not destination or destination not in chain:
                raise ValueError("named destination required")
            if preset is not None:
                if endpoint is not None or model is not None or preset not in doc["presets"]:
                    raise ValueError("ambiguous preset")
                profiles[destination] = deepcopy(doc["presets"][preset])
            elif endpoint is not None or model is not None:
                url = urlsplit(endpoint or "")
                if (not model or not model.strip() or url.scheme != "https" or not url.hostname
                        or url.username is not None or url.password is not None or url.query or url.fragment):
                    raise ValueError("explicit endpoint and model required")
                profiles[destination] = {"endpoint": endpoint, "model": model,
                    "capabilities": self.host.model_capabilities(ctx, endpoint, model)}
            if destination not in profiles:
                raise ValueError("unknown destination")
            target = profiles[destination]
            if effort is not None:
                if effort not in target.get("options", {}).get("effort", []):
                    raise ValueError("unsupported effort")
                target["reasoning_effort"] = effort
            if source_event is not None:
                if type(source_event) is not int or source_event <= 0:
                    raise ValueError("private source event required")
                self.host.require_source(ctx, {"event": source_event, "destination": destination})
        for label in chain:
            if label not in profiles:
                raise ValueError("unknown profile")
            profile = profiles[label]
            if task not in profile.get("capabilities", []):
                raise ValueError("missing model capability")
            if task == "image_generation" and profile.get("subscription"):
                raise ValueError("image API required")
        doc["routes"][task] = list(chain)
        # The installation resolves the message reference inside the same revision
        # check as the named destination change, without a paid probe.
        return self.host.save_models(ctx, operation, revision, doc, destination, source_event)
