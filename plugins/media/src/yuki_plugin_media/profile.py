"""Offline ASR profile migration. The host resolves the key after loading the profile."""

from dataclasses import asdict, dataclass
import json
import math
import re
from typing import get_args
from urllib.parse import urlsplit

from .audio import ASRProtocol


@dataclass(frozen=True, slots=True)
class Profile:
    base_url: str
    key_ref: str
    protocol: ASRProtocol = "chat_completions"
    model: str = "qwen3-asr-flash"
    timeout_seconds: float = 60
    max_download_bytes: int = 10_485_760
    max_duration_seconds: int = 180
    global_concurrency: int = 2
    queue_max_pending: int = 8

    def __post_init__(self):
        url = urlsplit(self.base_url)
        if (url.scheme != "https" or not url.hostname or url.username is not None or url.query or url.fragment
                or not re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", self.key_ref)):
            raise ValueError("invalid ASR connection")
        if self.protocol not in get_args(ASRProtocol) or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", self.model):
            raise ValueError("invalid ASR protocol or model")
        if (type(self.timeout_seconds) not in (int, float) or not math.isfinite(self.timeout_seconds)
                or not 0 < self.timeout_seconds <= 180):
            raise ValueError("invalid ASR timeout")
        for limit, cap in ((self.max_download_bytes, 20_971_520), (self.max_duration_seconds, 300),
                           (self.global_concurrency, 16), (self.queue_max_pending, 64)):
            if type(limit) is not int or not 0 < limit <= cap:
                raise ValueError("invalid ASR limit")

    def dump(self):
        return json.dumps(asdict(self), sort_keys=True)

    def provider(self, resolve, *, client=None):
        from .provider import HTTPASRProvider

        key = resolve(self.key_ref)
        if not key or not key.strip():
            raise ValueError("missing ASR key")
        return HTTPASRProvider(base_url=self.base_url, api_key=key, protocol=self.protocol, model=self.model,
                               timeout_seconds=self.timeout_seconds, client=client)


def migrate(*, asr, chat, vision):
    """Return an independent profile. Never consult chat standby routes or copy raw secrets."""
    if not asr.get("enabled", True):
        return None
    connection = asr
    if not asr.get("base_url") and not asr.get("key_ref"):
        if chat.get("asr_capable") is True:
            connection = chat
        elif vision.get("provider", "").casefold() == "qwen":
            connection = vision
        else:
            return None
    if not connection.get("base_url") or not connection.get("key_ref"):
        raise ValueError("incomplete ASR connection")
    settings = {name: asr[name] for name in Profile.__dataclass_fields__ if name in asr}
    settings.update(base_url=connection["base_url"], key_ref=connection["key_ref"])
    if connection is chat:
        for name in ("protocol", "model"):
            if "asr_" + name in chat:
                settings.setdefault(name, chat["asr_" + name])
    return Profile(**settings)
