"""Host-side native video dispatch. The host owns receipts, uploads, and access checks."""

from dataclasses import dataclass
from enum import StrEnum
import hashlib

from .messages import ChatVideo


class State(StrEnum):
    READ = "read"
    REJECTED = "rejected"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class Selection:
    event: int
    slot: int
    version: str

    def resolve(self, open_original):
        # open_original must re-authorize even when a previous request already read this attachment.
        content = open_original(self.event, self.slot, self.version)
        if content is None or hashlib.sha256(content).hexdigest() != self.version:
            raise PermissionError("source_unavailable")
        return content


@dataclass(frozen=True)
class Result:
    state: State
    receipt: str | None = None
    text: str = ""
    audio: bool = False


def dispatch(selected, *, host, protocol, video_input, subscription=False):
    """send_once reserves a durable receipt before dispatch and reconciles by selection on replay."""
    source = selected.resolve(host.open_original)
    if (subscription or video_input is not True or source[4:8] != b"ftyp"
            or protocol not in {"chat_completions", "responses", "anthropic_messages", "gemini"}):
        return host.frames(selected)
    if host.cancelled():
        return Result(State.CANCELLED)
    try:
        # The upload context releases the provider file on every exit, even on cancellation.
        with host.stage(protocol, ChatVideo.from_bytes(source)) as prepared:
            if host.cancelled():
                return Result(State.CANCELLED)
            selected.resolve(host.open_original)
            result = host.send_once(selected, prepared)
    except (TimeoutError, ConnectionError):
        return Result(State.UNKNOWN)
    if host.cancelled():
        return Result(State.CANCELLED, result.receipt)
    selected.resolve(host.open_original)
    if result.state in (State.REJECTED, State.UNSUPPORTED):
        return host.frames(selected)
    return result
