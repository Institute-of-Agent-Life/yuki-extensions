"""Message models shared by adapters and business services."""

from __future__ import annotations

from base64 import b64encode
from dataclasses import dataclass, field
from enum import StrEnum


class ReasoningEffort(StrEnum):
    """Provider-neutral reasoning effort values used by Responses APIs."""

    NONE = "none"
    MINIMAL = "minimal"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


class NativeToolType(StrEnum):
    """Provider-executed tools supported by the compatibility layer."""

    WEB_SEARCH = "web_search"


class NativeToolStatus(StrEnum):
    """Normalized lifecycle state for a provider-executed tool."""

    IN_PROGRESS = "in_progress"
    SEARCHING = "searching"
    COMPLETED = "completed"
    FAILED = "failed"


class CitationOrigin(StrEnum):
    """Where a provider-neutral source URL was recovered."""

    ANNOTATION = "annotation"
    NATIVE_RESULT = "native_result"
    OPEN_PAGE_ACTION = "open_page_action"
    ANSWER_TEXT = "answer_text"


class ModelResponseStatus(StrEnum):
    """Successful provider response states returned to the Agent loop."""

    COMPLETED = "completed"
    INCOMPLETE = "incomplete"


@dataclass(frozen=True, slots=True)
class ProviderContinuation:
    """Opaque provider-owned state that may only live inside one Agent turn."""

    provider: str
    protocol: str
    payload: object = field(repr=False)
    profile_id: str = ""


_MP4_PREFIX = "data:video/mp4;base64,"


@dataclass(frozen=True, slots=True)
class ChatImage:
    """Ephemeral, locally validated image; never a remote URL or persisted history."""

    data_url: str = field(repr=False)
    source: str = "current"
    video_timestamp_seconds: float | None = None
    # Host-only source dependencies retained in private checkpoints. Adapters
    # encode pixels, never these authorization identities.
    conversation_id: str | None = None
    generation: int | None = None
    source_event_id: int | None = None
    attachment_index: int | None = None
    content_hash: str | None = None
    expires_at: str | None = None
    artifact_id: str | None = None
    workspace_path: str | None = None
    version: str | None = None
    tool_handle: str | None = None
    plugin_id: str | None = None
    plugin_media_handle: str | None = None
    plugin_tool_name: str | None = None
    plugin_approval_revision: str | None = None

    def __post_init__(self) -> None:
        if not self.data_url.startswith(("data:image/jpeg;base64,", "data:image/png;base64,")):
            raise ValueError("chat image must be a prepared inline image")
        if self.source not in {"current", "reply", "history", "workspace", "tool"}:
            raise ValueError("invalid image source")


@dataclass(frozen=True, slots=True)
class ChatVideo(ChatImage):
    """A whole MP4 recording, for one request of its own; never part of a chat's history."""

    # Where the vendor keeps it, for one that reads uploaded files only.
    file_id: str | None = None

    def __post_init__(self) -> None:
        if not self.data_url.startswith(_MP4_PREFIX):
            raise ValueError("chat video must be a prepared inline MP4")

    @classmethod
    def from_bytes(cls, data: bytes) -> ChatVideo:
        return cls(_MP4_PREFIX + b64encode(data).decode())

    @property
    def base64(self) -> str:
        return self.data_url.removeprefix(_MP4_PREFIX)


@dataclass(frozen=True, slots=True, weakref_slot=True)
class ChatMessage:
    """A message sent to a chat completion API, including tool-call turns."""

    role: str
    content: str | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    reasoning_content: str | None = None
    images: tuple[ChatImage, ...] = field(default=(), repr=False)
    response_item: ProviderContinuation | None = field(default=None, repr=False)
    # A serialization hint on the original message, not part of its public evidence.
    cache_breakpoint: bool = field(default=False, compare=False)
    # The same kind of hint on a message composed for one turn: which part of ``content``
    # is the chat line that later turns repeat. Before it stands program state of this turn,
    # after it untrusted material of this turn. An empty span at the end marks pure state,
    # one at the start pure material, such as the blocks of a Work.
    chat_span: tuple[int, int] | None = field(default=None, compare=False)

    @property
    def videos(self) -> tuple[ChatVideo, ...]:
        return tuple(image for image in self.images if isinstance(image, ChatVideo))

    @property
    def pictures(self) -> tuple[ChatImage, ...]:
        return tuple(image for image in self.images if not isinstance(image, ChatVideo))


@dataclass(frozen=True, slots=True)
class ToolFunction:
    """A provider-neutral function tool call."""

    name: str
    arguments: str


@dataclass(frozen=True, slots=True)
class ToolCall:
    """A provider-neutral tool call."""

    id: str
    function: ToolFunction
    type: str = "function"


@dataclass(frozen=True, slots=True)
class ChatTool:
    """A JSON-schema function tool exposed to the model."""

    name: str
    description: str
    parameters: dict[str, object]
    # Host policy carried by the declaration itself: capability namespace and
    # effect (a CapabilityEffect value). Core tools need both to be bound.
    namespace: str = ""
    effect: str = ""
    aliases: tuple[str, ...] = ()
    use_when: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    schema_version: str = "1"
    # Host-only policy: read-only operations may still observe changing state.
    result_cacheable: bool = True


@dataclass(frozen=True, slots=True)
class NativeToolDefinition:
    """One provider-executed tool authorized for this request."""

    type: NativeToolType


@dataclass(frozen=True, slots=True)
class NativeToolEvent:
    """Sanitized event emitted by a provider-executed tool."""

    tool_type: NativeToolType
    call_id: str
    status: NativeToolStatus
    action_type: str = ""
    query: str = field(default="", repr=False)
    url: str = field(default="", repr=False)
    error_category: str | None = None


@dataclass(frozen=True, slots=True)
class ResponseCitation:
    """Provider-returned or deterministically recovered public citation."""

    url: str = field(repr=False)
    title: str = ""
    origin: CitationOrigin = CitationOrigin.ANNOTATION
    call_id: str | None = None
    snippet: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True, weakref_slot=True)
class FunctionCallOutput:
    """Result of a local Function Tool for a Responses continuation."""

    call_id: str
    output: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class ChatRequest:
    """Provider-independent chat request."""

    messages: tuple[ChatMessage, ...]
    model: str = ""
    temperature: float | None = None
    max_output_tokens: int | None = None
    thinking_enabled: bool | None = None
    reasoning_effort: ReasoningEffort | None = None
    tools: tuple[ChatTool, ...] = ()
    tool_choice: str | None = None
    response_format: dict[str, object] | None = None
    structured_output: bool = False
    native_tools: tuple[NativeToolDefinition, ...] = ()
    continuation: ProviderContinuation | None = None
    continuation_items: tuple[ChatMessage | FunctionCallOutput, ...] = ()
    request_chain_id: str = ""

    # Trusted conversation/execution identity, transported outside model content.
    provider_session_id: str | None = None
