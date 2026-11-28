"""Anthropic Messages API models and translators to/from the internal (OpenAI Chat) shape.

Supported subset: see docs/compatibility.md. Policies (never pretend):

* Rejected with ``unsupported_parameter``/``unsupported_feature``: ``thinking``, ``mcp_servers``,
  ``container``, ``service_tier`` and any other unknown top-level field; server tools (tools with a
  ``type`` other than ``custom``); ``document``/``thinking``/``search_result``/server-tool content blocks;
  images inside ``tool_result``.
* Ignored (documented, semantics unchanged): ``cache_control`` on blocks/tools (prompt-caching hints only
  affect cost); explicit ``null`` values.
* ``tool_result.is_error = true`` is translated by prefixing the tool message text with ``[tool error] ``
  because the OpenAI tool message has no error flag.
* ``stop_reason`` for a matched stop sequence cannot be distinguished from a natural stop on OpenAI-shaped
  upstreams; both translate to ``end_turn`` with ``stop_sequence: null``.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from keyladder.protocol.errors import ProtocolError, TranslationError
from keyladder.protocol.openai_chat import (
    DEFAULT_LIMITS,
    AnyMessage,
    AssistantMessage,
    ChatCompletion,
    ChatCompletionChunk,
    ChatCompletionRequest,
    Choice,
    ChoiceDelta,
    ChunkChoice,
    DeveloperMessage,
    FinishReason,
    FunctionCall,
    FunctionDefinition,
    ImageURL,
    ImageURLPart,
    InputLimits,
    NamedToolChoice,
    NamedToolChoiceFunction,
    ResponseFormatText,
    ResponseFunctionCall,
    ResponseMessage,
    ResponseToolCall,
    StreamOptions,
    SystemMessage,
    TextPart,
    ToolCall,
    ToolCallDelta,
    ToolCallFunctionDelta,
    ToolCallIndexer,
    ToolDefinition,
    ToolMessage,
    Usage,
    UserMessage,
    _check_semantics,
    check_limits,
    content_text,
    validation_error_to_protocol,
)
from keyladder.protocol.sse import SSEEvent, encode_json

ANTHROPIC_VERSION = "2023-06-01"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, strict=True)


class _Open(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)


# --------------------------------------------------------------------------------------------------------
# Request models
# --------------------------------------------------------------------------------------------------------


class ATextBlock(_Strict):
    type: Literal["text"]
    text: str
    cache_control: dict[str, Any] | None = None


class ABase64Source(_Strict):
    type: Literal["base64"]
    media_type: Literal["image/jpeg", "image/png", "image/gif", "image/webp"]
    data: str = Field(min_length=1)


class AURLSource(_Strict):
    type: Literal["url"]
    url: str = Field(min_length=1, pattern=r"^https://")


class AImageBlock(_Strict):
    type: Literal["image"]
    source: Annotated[ABase64Source | AURLSource, Field(discriminator="type")]
    cache_control: dict[str, Any] | None = None


class AToolUseBlock(_Strict):
    type: Literal["tool_use"]
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    input: dict[str, Any]
    cache_control: dict[str, Any] | None = None


ToolResultContentBlock = Annotated[ATextBlock | AImageBlock, Field(discriminator="type")]


class AToolResultBlock(_Strict):
    type: Literal["tool_result"]
    tool_use_id: str = Field(min_length=1)
    content: str | list[ToolResultContentBlock] | None = None
    is_error: bool | None = None
    cache_control: dict[str, Any] | None = None


ContentBlockParam = Annotated[
    ATextBlock | AImageBlock | AToolUseBlock | AToolResultBlock, Field(discriminator="type")
]


class AMessage(_Strict):
    role: Literal["user", "assistant"]
    content: str | list[ContentBlockParam]


class ATool(_Strict):
    type: Literal["custom"] | None = None
    name: str = Field(pattern=r"^[A-Za-z0-9_\-]{1,64}$")
    description: str | None = None
    input_schema: dict[str, Any]
    cache_control: dict[str, Any] | None = None


class AToolChoiceAuto(_Strict):
    type: Literal["auto"]
    disable_parallel_tool_use: bool | None = None


class AToolChoiceAny(_Strict):
    type: Literal["any"]
    disable_parallel_tool_use: bool | None = None


class AToolChoiceTool(_Strict):
    type: Literal["tool"]
    name: str = Field(min_length=1)
    disable_parallel_tool_use: bool | None = None


class AToolChoiceNone(_Strict):
    type: Literal["none"]


AToolChoice = Annotated[
    AToolChoiceAuto | AToolChoiceAny | AToolChoiceTool | AToolChoiceNone, Field(discriminator="type")
]


class AMetadata(_Strict):
    user_id: str | None = Field(default=None, max_length=256)


class MessagesRequest(_Strict):
    model: str = Field(min_length=1, max_length=256)
    max_tokens: int = Field(ge=1)
    messages: list[AMessage] = Field(min_length=1)
    system: str | list[ATextBlock] | None = None
    tools: list[ATool] | None = None
    tool_choice: AToolChoice | None = None
    stop_sequences: list[str] | None = None
    temperature: float | None = Field(default=None, ge=0, le=1)
    top_p: float | None = Field(default=None, ge=0, le=1)
    top_k: int | None = Field(default=None, ge=0)
    stream: bool | None = None
    metadata: AMetadata | None = None


_MESSAGES_FIELDS = frozenset(MessagesRequest.model_fields)
_FEATURE_HINTS = {
    "thinking": "Extended thinking is not supported by Keyladder.",
    "mcp_servers": "MCP servers are not supported by Keyladder.",
    "container": "Code execution containers are not supported by Keyladder.",
    "service_tier": "service_tier is not supported by Keyladder.",
}


def _clean_block(block: Any, param: str) -> Any:
    """Drop null-valued keys (SDKs echo them back) and the default ``caller: {"type": "direct"}``."""
    if not isinstance(block, dict):
        return block
    out = {k: v for k, v in block.items() if v is not None}
    caller = out.get("caller")
    if caller is not None:
        if caller == {"type": "direct"}:
            out.pop("caller")
        else:
            raise ProtocolError(
                "unsupported_feature", "Server-side tool callers are not supported.", param=f"{param}.caller"
            )
    return out


def _clean_message(msg: Any, i: int) -> Any:
    if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
        return msg
    return {
        **msg,
        "content": [_clean_block(b, f"messages[{i}].content[{j}]") for j, b in enumerate(msg["content"])],
    }


def parse_messages_request(data: Any) -> MessagesRequest:
    """Validate a decoded ``/v1/messages`` body or raise ``ProtocolError`` (never ``RecursionError``)."""
    try:
        return _parse_messages_request(data)
    except RecursionError:
        raise ProtocolError("request_too_large", "Request nesting is too deep.") from None


def _parse_messages_request(data: Any) -> MessagesRequest:
    if not isinstance(data, dict):
        raise ProtocolError("invalid_request", "Request body must be a JSON object.")
    known: dict[str, Any] = {}
    for key, value in data.items():
        if key in _MESSAGES_FIELDS:
            if value is not None:
                known[key] = value
        elif value is None:
            continue
        else:
            hint = _FEATURE_HINTS.get(str(key), f"Unsupported parameter: '{key}'.")
            raise ProtocolError("unsupported_parameter", hint, param=str(key))
    if isinstance(known.get("messages"), list):
        known["messages"] = [_clean_message(m, i) for i, m in enumerate(known["messages"])]
    for i, tool in enumerate(known.get("tools") or []):
        if isinstance(tool, dict) and tool.get("type") not in (None, "custom"):
            raise ProtocolError(
                "unsupported_feature",
                f"Server tool type '{tool.get('type')}' is not supported; only client (custom) tools.",
                param=f"tools[{i}].type",
            )
    try:
        return MessagesRequest.model_validate(known)
    except ValidationError as exc:
        raise validation_error_to_protocol(exc) from None


# --------------------------------------------------------------------------------------------------------
# Response and stream models
# --------------------------------------------------------------------------------------------------------


class ATextOut(_Open):
    type: Literal["text"] = "text"
    text: str


class AToolUseOut(_Open):
    type: Literal["tool_use"] = "tool_use"
    id: str
    name: str
    input: dict[str, Any]


ContentBlockOut = Annotated[ATextOut | AToolUseOut, Field(discriminator="type")]

StopReason = Literal[
    "end_turn",
    "max_tokens",
    "stop_sequence",
    "tool_use",
    "pause_turn",
    "refusal",
    "model_context_window_exceeded",
]


class AUsage(_Open):
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cache_creation_input_tokens: int | None = None
    cache_read_input_tokens: int | None = None


class MessagesResponse(_Open):
    id: str
    type: Literal["message"] = "message"
    role: Literal["assistant"] = "assistant"
    model: str
    content: list[ContentBlockOut]
    stop_reason: StopReason | None = None
    stop_sequence: str | None = None
    usage: AUsage = Field(default_factory=AUsage)


class AErrorDetail(_Open):
    type: str
    message: str


class AErrorResponse(_Open):
    type: Literal["error"] = "error"
    error: AErrorDetail
    request_id: str | None = None


class MessageStartEvent(_Open):
    type: Literal["message_start"] = "message_start"
    message: MessagesResponse


class ContentBlockStartEvent(_Open):
    type: Literal["content_block_start"] = "content_block_start"
    index: int
    content_block: ContentBlockOut


class TextDelta(_Open):
    type: Literal["text_delta"] = "text_delta"
    text: str


class InputJSONDelta(_Open):
    type: Literal["input_json_delta"] = "input_json_delta"
    partial_json: str


class OtherDelta(_Open):
    """Delta types Keyladder never requests (thinking/signature/citations); tolerated and ignored."""

    type: Literal["thinking_delta", "signature_delta", "citations_delta"]


BlockDelta = Annotated[TextDelta | InputJSONDelta | OtherDelta, Field(discriminator="type")]


class ContentBlockDeltaEvent(_Open):
    type: Literal["content_block_delta"] = "content_block_delta"
    index: int
    delta: BlockDelta


class ContentBlockStopEvent(_Open):
    type: Literal["content_block_stop"] = "content_block_stop"
    index: int


class MessageDeltaBody(_Open):
    stop_reason: StopReason | None = None
    stop_sequence: str | None = None


class MessageDeltaUsage(_Open):
    output_tokens: int = Field(ge=0)
    input_tokens: int | None = None


class MessageDeltaEvent(_Open):
    type: Literal["message_delta"] = "message_delta"
    delta: MessageDeltaBody
    usage: MessageDeltaUsage


class MessageStopEvent(_Open):
    type: Literal["message_stop"] = "message_stop"


class PingEvent(_Open):
    type: Literal["ping"] = "ping"


class ErrorEvent(_Open):
    type: Literal["error"] = "error"
    error: AErrorDetail


StreamEvent = Annotated[
    MessageStartEvent
    | ContentBlockStartEvent
    | ContentBlockDeltaEvent
    | ContentBlockStopEvent
    | MessageDeltaEvent
    | MessageStopEvent
    | PingEvent
    | ErrorEvent,
    Field(discriminator="type"),
]
_STREAM_EVENT_ADAPTER: TypeAdapter[StreamEvent] = TypeAdapter(StreamEvent)

AnyStreamEvent = (
    MessageStartEvent
    | ContentBlockStartEvent
    | ContentBlockDeltaEvent
    | ContentBlockStopEvent
    | MessageDeltaEvent
    | MessageStopEvent
    | PingEvent
    | ErrorEvent
)


def parse_stream_event(event: SSEEvent) -> AnyStreamEvent:
    """Parse one SSE event from an Anthropic stream. Raises ``TranslationError`` on malformed input."""
    try:
        payload = json.loads(event.data)
    except (ValueError, RecursionError):
        raise TranslationError("Anthropic stream event is not valid JSON.") from None
    try:
        return _STREAM_EVENT_ADAPTER.validate_python(payload)
    except ValidationError:
        raise TranslationError("Anthropic stream event has an unexpected shape.") from None


def event_to_sse(event: AnyStreamEvent) -> bytes:
    return encode_json(event.model_dump(mode="json", exclude_none=True), event=event.type)


def error_event(error_type: str, message: str) -> ErrorEvent:
    return ErrorEvent(error=AErrorDetail(type=error_type, message=message))


# --------------------------------------------------------------------------------------------------------
# Anthropic request -> internal request
# --------------------------------------------------------------------------------------------------------


@dataclass
class TranslationReport:
    """What a translation ignored or adjusted (surfaced in traces)."""

    ignored: list[str] = field(default_factory=list)
    adjustments: list[str] = field(default_factory=list)


def _image_to_part(block: AImageBlock) -> ImageURLPart:
    src = block.source
    url = f"data:{src.media_type};base64,{src.data}" if isinstance(src, ABase64Source) else src.url
    return ImageURLPart(type="image_url", image_url=ImageURL(url=url))


def _tool_result_text(block: AToolResultBlock, param: str) -> str:
    if block.content is None:
        text = ""
    elif isinstance(block.content, str):
        text = block.content
    else:
        parts: list[str] = []
        for j, sub in enumerate(block.content):
            if isinstance(sub, AImageBlock):
                raise ProtocolError(
                    "unsupported_feature",
                    "Images inside tool_result are not supported.",
                    param=f"{param}.content[{j}]",
                )
            parts.append(sub.text)
        text = "\n".join(parts)
    if block.is_error:
        text = f"[tool error] {text}"
    return text


def anthropic_to_internal(
    req: MessagesRequest, *, limits: InputLimits = DEFAULT_LIMITS
) -> tuple[ChatCompletionRequest, TranslationReport]:
    """Translate a Messages request into the internal OpenAI-shaped request (``ProtocolError`` only)."""
    try:
        return _anthropic_to_internal(req, limits=limits)
    except RecursionError:
        raise ProtocolError("request_too_large", "Request nesting is too deep.") from None


def _anthropic_to_internal(
    req: MessagesRequest, *, limits: InputLimits = DEFAULT_LIMITS
) -> tuple[ChatCompletionRequest, TranslationReport]:
    """Translate a Messages request into the internal OpenAI-shaped request."""
    report = TranslationReport()
    messages: list[AnyMessage] = []

    def note_cache(obj: Any, where: str) -> None:
        if getattr(obj, "cache_control", None) is not None and where not in report.ignored:
            report.ignored.append(where)

    if req.system is not None:
        if isinstance(req.system, str):
            if req.system:
                messages.append(SystemMessage(role="system", content=req.system))
        else:
            for b in req.system:
                note_cache(b, "system.cache_control")
            # Joined into one string: several OpenAI-compatible hosts reject array content for system.
            joined = "\n\n".join(b.text for b in req.system if b.text)
            if joined:
                messages.append(SystemMessage(role="system", content=joined))

    for i, msg in enumerate(req.messages):
        param = f"messages[{i}]"
        blocks: list[Any] = (
            [ATextBlock(type="text", text=msg.content)] if isinstance(msg.content, str) else list(msg.content)
        )
        if msg.role == "assistant":
            texts: list[str] = []
            calls: list[ToolCall] = []
            for j, b in enumerate(blocks):
                note_cache(b, "messages.cache_control")
                if isinstance(b, ATextBlock):
                    texts.append(b.text)
                elif isinstance(b, AToolUseBlock):
                    calls.append(
                        ToolCall(
                            id=b.id,
                            function=FunctionCall(
                                name=b.name,
                                arguments=json.dumps(b.input, separators=(",", ":"), ensure_ascii=False),
                            ),
                        )
                    )
                else:
                    raise ProtocolError(
                        "invalid_request",
                        f"Block type '{b.type}' is not allowed in an assistant message.",
                        param=f"{param}.content[{j}]",
                    )
            messages.append(
                AssistantMessage(
                    role="assistant", content="".join(texts) if texts else None, tool_calls=calls or None
                )
            )
            continue
        # user message: tool_result blocks become tool messages (in order), the rest one user message
        user_parts: list[TextPart | ImageURLPart] = []
        for j, b in enumerate(blocks):
            note_cache(b, "messages.cache_control")
            if isinstance(b, AToolResultBlock):
                if user_parts:
                    messages.append(UserMessage(role="user", content=user_parts))
                    user_parts = []
                messages.append(
                    ToolMessage(
                        role="tool",
                        tool_call_id=b.tool_use_id,
                        content=_tool_result_text(b, f"{param}.content[{j}]"),
                    )
                )
            elif isinstance(b, ATextBlock):
                user_parts.append(TextPart(type="text", text=b.text))
            elif isinstance(b, AImageBlock):
                user_parts.append(_image_to_part(b))
            else:
                raise ProtocolError(
                    "invalid_request",
                    f"Block type '{b.type}' is not allowed in a user message.",
                    param=f"{param}.content[{j}]",
                )
        if user_parts:
            if len(user_parts) == 1 and isinstance(user_parts[0], TextPart) and isinstance(msg.content, str):
                messages.append(UserMessage(role="user", content=msg.content))
            else:
                messages.append(UserMessage(role="user", content=user_parts))

    tools: list[ToolDefinition] | None = None
    if req.tools:
        tools = []
        for t in req.tools:
            note_cache(t, "tools.cache_control")
            tools.append(
                ToolDefinition(
                    type="function",
                    function=FunctionDefinition(
                        name=t.name, description=t.description, parameters=t.input_schema
                    ),
                )
            )

    tool_choice: Any = None
    parallel: bool | None = None
    tc = req.tool_choice
    if tc is not None:
        if isinstance(tc, AToolChoiceAuto):
            tool_choice = "auto"
        elif isinstance(tc, AToolChoiceAny):
            tool_choice = "required"
        elif isinstance(tc, AToolChoiceTool):
            tool_choice = NamedToolChoice(type="function", function=NamedToolChoiceFunction(name=tc.name))
        else:
            tool_choice = "none"
        if not isinstance(tc, AToolChoiceNone) and tc.disable_parallel_tool_use:
            parallel = False
        if not tools:
            # Anthropic tolerates tool_choice without tools; OpenAI does not. Drop it explicitly.
            report.adjustments.append("dropped_tool_choice_without_tools")
            tool_choice = None
            parallel = None

    passthrough: dict[str, Any] = {}
    if req.top_k is not None:
        passthrough["top_k"] = req.top_k

    internal = ChatCompletionRequest(
        model=req.model,
        messages=messages,
        tools=tools,
        tool_choice=tool_choice,
        parallel_tool_calls=parallel,
        max_tokens=req.max_tokens,
        temperature=req.temperature,
        top_p=req.top_p,
        stop=list(req.stop_sequences) if req.stop_sequences else None,
        stream=bool(req.stream) or None,
        stream_options=StreamOptions(include_usage=True) if req.stream else None,
        user=req.metadata.user_id if req.metadata and req.metadata.user_id else None,
    )
    internal = internal.with_passthrough(passthrough)
    if not internal.messages:
        raise ProtocolError(
            "invalid_request", "messages must contain at least one non-empty message.", param="messages"
        )
    _check_semantics(internal)
    check_limits(internal, limits)
    return internal, report


# --------------------------------------------------------------------------------------------------------
# Internal request -> Anthropic request (used by the native Anthropic adapter)
# --------------------------------------------------------------------------------------------------------

_DATA_URL = re.compile(r"^data:(image/(?:jpeg|png|gif|webp));base64,(.+)$", re.DOTALL)


def _part_to_block(part: TextPart | ImageURLPart, param: str) -> dict[str, Any]:
    if isinstance(part, TextPart):
        return {"type": "text", "text": part.text}
    url = part.image_url.url
    m = _DATA_URL.match(url)
    if m:
        return {"type": "image", "source": {"type": "base64", "media_type": m.group(1), "data": m.group(2)}}
    if url.startswith("https://"):
        return {"type": "image", "source": {"type": "url", "url": url}}
    raise ProtocolError("unsupported_feature", "Unsupported image URL form for Anthropic.", param=param)


def internal_to_anthropic_request(
    req: ChatCompletionRequest, *, upstream_model: str, default_max_tokens: int = 4096
) -> tuple[dict[str, Any], list[str]]:
    """Build an Anthropic Messages request body. Returns ``(body, adjustments)``.

    Raises ``ProtocolError`` for features that cannot be expressed (JSON response formats, reasoning
    effort, logprobs, temperature > 1). Parameters with no Anthropic equivalent that only affect sampling
    must already have been dropped or rejected by the adapter's profile policy.
    """
    adjustments: list[str] = []
    if req.response_format is not None and not isinstance(req.response_format, ResponseFormatText):
        raise ProtocolError(
            "unsupported_parameter",
            "response_format is not supported by the Anthropic adapter.",
            param="response_format",
        )
    if req.reasoning_effort is not None:
        raise ProtocolError(
            "unsupported_parameter",
            "reasoning_effort is not supported by the Anthropic adapter.",
            param="reasoning_effort",
        )
    if req.logprobs or req.top_logprobs is not None:
        raise ProtocolError(
            "unsupported_parameter", "logprobs are not supported by Anthropic.", param="logprobs"
        )
    if req.temperature is not None and req.temperature > 1:
        raise ProtocolError(
            "unsupported_parameter", "Anthropic accepts temperature in [0, 1] only.", param="temperature"
        )

    system_blocks: list[dict[str, Any]] = []
    out_msgs: list[dict[str, Any]] = []
    seen_conversation = False
    hoisted = False

    def append(role: str, blocks: list[dict[str, Any]]) -> None:
        if not blocks:
            return
        if out_msgs and out_msgs[-1]["role"] == role:
            prev = out_msgs[-1]["content"]
            # tool_result blocks must precede other blocks within a user message
            if (
                role == "user"
                and blocks[0]["type"] == "tool_result"
                and any(b["type"] != "tool_result" for b in prev)
            ):
                out_msgs.append({"role": role, "content": blocks})
                return
            prev.extend(blocks)
        else:
            out_msgs.append({"role": role, "content": blocks})

    for i, msg in enumerate(req.messages):
        param = f"messages[{i}]"
        if isinstance(msg, SystemMessage | DeveloperMessage):
            if seen_conversation:
                hoisted = True
            text = content_text(msg.content, sep="\n")
            if text:
                system_blocks.append({"type": "text", "text": text})
            continue
        seen_conversation = True
        if isinstance(msg, UserMessage):
            if isinstance(msg.content, str):
                blocks: list[dict[str, Any]] = [{"type": "text", "text": msg.content}] if msg.content else []
            else:
                blocks = [_part_to_block(p, f"{param}.content[{j}]") for j, p in enumerate(msg.content)]
            append("user", blocks)
        elif isinstance(msg, AssistantMessage):
            blocks = []
            text = content_text(msg.content)
            if text:
                blocks.append({"type": "text", "text": text})
            for j, call in enumerate(msg.tool_calls or []):
                try:
                    args = json.loads(call.function.arguments) if call.function.arguments.strip() else {}
                except (ValueError, RecursionError):
                    raise ProtocolError(
                        "invalid_request",
                        "Assistant tool call arguments are not valid JSON.",
                        param=f"{param}.tool_calls[{j}].function.arguments",
                    ) from None
                if not isinstance(args, dict):
                    raise ProtocolError(
                        "invalid_request",
                        "Assistant tool call arguments must be a JSON object.",
                        param=f"{param}.tool_calls[{j}].function.arguments",
                    )
                blocks.append({"type": "tool_use", "id": call.id, "name": call.function.name, "input": args})
            append("assistant", blocks)
        else:
            append(
                "user",
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": msg.tool_call_id,
                        "content": content_text(msg.content),
                    }
                ],
            )
    if hoisted:
        adjustments.append("hoisted_system_messages")

    max_tokens = req.effective_max_output()
    if max_tokens is None:
        max_tokens = default_max_tokens
        adjustments.append(f"defaulted_max_tokens:{default_max_tokens}")

    body: dict[str, Any] = {"model": upstream_model, "max_tokens": max_tokens, "messages": out_msgs}
    if system_blocks:
        body["system"] = system_blocks
    if req.temperature is not None:
        body["temperature"] = req.temperature
    if req.top_p is not None:
        body["top_p"] = req.top_p
    if "top_k" in req.passthrough:
        body["top_k"] = req.passthrough["top_k"]
    stops = req.stop_list()
    if stops:
        body["stop_sequences"] = stops
    if req.user:
        body["metadata"] = {"user_id": req.user}
    if req.stream:
        body["stream"] = True
    if req.tools:
        body["tools"] = [
            {
                "name": t.function.name,
                **({"description": t.function.description} if t.function.description else {}),
                "input_schema": t.function.parameters or {"type": "object", "properties": {}},
            }
            for t in req.tools
        ]
        choice: dict[str, Any] | None = None
        tc = req.tool_choice
        if tc == "auto":
            choice = {"type": "auto"}
        elif tc == "required":
            choice = {"type": "any"}
        elif tc == "none":
            choice = {"type": "none"}
        elif isinstance(tc, NamedToolChoice):
            choice = {"type": "tool", "name": tc.function.name}
        if req.parallel_tool_calls is False:
            choice = choice or {"type": "auto"}
            if choice["type"] != "none":
                choice["disable_parallel_tool_use"] = True
        if choice is not None:
            body["tool_choice"] = choice
        if any(t.function.strict for t in req.tools):
            adjustments.append("ignored_tool_strict")
    return body, adjustments


# --------------------------------------------------------------------------------------------------------
# Responses
# --------------------------------------------------------------------------------------------------------

_STOP_TO_FINISH: dict[str, FinishReason] = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "pause_turn": "stop",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
}
_FINISH_TO_STOP: dict[str, StopReason] = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "content_filter": "refusal",
}


def stop_reason_to_finish(stop_reason: str | None) -> FinishReason | None:
    if stop_reason is None:
        return None
    try:
        return _STOP_TO_FINISH[stop_reason]
    except KeyError:
        raise TranslationError(f"Unknown Anthropic stop_reason '{stop_reason}'.") from None


def finish_to_stop_reason(finish: str | None) -> StopReason | None:
    if finish is None:
        return None
    return _FINISH_TO_STOP.get(finish, "end_turn")


def _parse_tool_arguments(arguments: str, where: str) -> dict[str, Any]:
    if not arguments.strip():
        return {}
    try:
        value = json.loads(arguments)
    except (ValueError, RecursionError):
        raise TranslationError("Upstream tool call arguments are not valid JSON.", param=where) from None
    if not isinstance(value, dict):
        raise TranslationError("Upstream tool call arguments are not a JSON object.", param=where)
    return value


def anthropic_message_id() -> str:
    return f"msg_{uuid.uuid4().hex[:24]}"


def internal_response_to_anthropic(resp: ChatCompletion, *, model: str | None = None) -> MessagesResponse:
    """Translate an internal completion to a Messages response (for the ``/v1/messages`` endpoint)."""
    choice = resp.choices[0]
    content: list[ATextOut | AToolUseOut] = []
    text = choice.message.content or ""
    if text:
        content.append(ATextOut(text=text))
    for i, call in enumerate(choice.message.tool_calls or []):
        content.append(
            AToolUseOut(
                id=call.id,
                name=call.function.name,
                input=_parse_tool_arguments(call.function.arguments, f"choices[0].message.tool_calls[{i}]"),
            )
        )
    if not content and choice.message.refusal:
        content.append(ATextOut(text=choice.message.refusal))
    usage = AUsage(
        input_tokens=resp.usage.prompt_tokens if resp.usage else 0,
        output_tokens=resp.usage.completion_tokens if resp.usage else 0,
    )
    rid = resp.id if resp.id.startswith("msg_") else anthropic_message_id()
    return MessagesResponse(
        id=rid,
        model=model or resp.model,
        content=content,
        stop_reason=finish_to_stop_reason(choice.finish_reason) or "end_turn",
        stop_sequence=None,
        usage=usage,
    )


def anthropic_response_to_internal(raw: Any) -> ChatCompletion:
    """Translate an upstream Messages response to the internal completion. Raises ``TranslationError``."""
    try:
        msg = MessagesResponse.model_validate(raw)
    except ValidationError:
        raise TranslationError("Upstream Anthropic response has an unexpected shape.") from None
    texts: list[str] = []
    calls: list[ResponseToolCall] = []
    for block in msg.content:
        if isinstance(block, ATextOut):
            texts.append(block.text)
        else:
            calls.append(
                ResponseToolCall(
                    id=block.id,
                    function=ResponseFunctionCall(
                        name=block.name,
                        arguments=json.dumps(block.input, separators=(",", ":"), ensure_ascii=False),
                    ),
                )
            )
    input_tokens = (
        msg.usage.input_tokens
        + (msg.usage.cache_creation_input_tokens or 0)
        + (msg.usage.cache_read_input_tokens or 0)
    )
    return ChatCompletion(
        id=msg.id,
        model=msg.model,
        choices=[
            Choice(
                index=0,
                message=ResponseMessage(content="".join(texts) if texts else None, tool_calls=calls or None),
                finish_reason=stop_reason_to_finish(msg.stop_reason),
            )
        ],
        usage=Usage(
            prompt_tokens=input_tokens,
            completion_tokens=msg.usage.output_tokens,
            total_tokens=input_tokens + msg.usage.output_tokens,
        ),
    )


# --------------------------------------------------------------------------------------------------------
# Streaming: internal (OpenAI) chunks -> Anthropic events
# --------------------------------------------------------------------------------------------------------

ToolStreamMode = Literal["live", "buffered"]


@dataclass
class _OpenToolBlock:
    block_index: int
    id: str
    name: str
    args: list[str] = field(default_factory=list)


class OpenAIToAnthropicStream:
    """Stateful translator from OpenAI chunks to Anthropic stream events.

    * Emits ``message_start`` on the first chunk, then content blocks with sequential indices in order of
      first appearance (text and tool calls may interleave; a new block closes the previous one).
    * ``tool_mode="live"`` streams tool arguments as ``input_json_delta`` as they arrive. If an upstream
      sends argument fragments for a tool call whose block has already been closed (interleaved parallel
      calls, which OpenAI-spec upstreams do not do) a ``TranslationError`` is raised.
    * ``tool_mode="buffered"`` emits every tool_use block (start, one delta, stop) at the end, which is
      valid for any interleaving at the cost of argument-streaming latency.
    * ``finish()`` must be called once upstream completes; it emits ``message_delta`` (stop reason and
      cumulative usage) and ``message_stop``.
    """

    def __init__(
        self,
        *,
        model: str,
        message_id: str | None = None,
        input_tokens: int = 0,
        tool_mode: ToolStreamMode = "live",
    ) -> None:
        self.model = model
        self.message_id = message_id or anthropic_message_id()
        self.input_tokens = input_tokens
        self.tool_mode = tool_mode
        self.started = False
        self.finished = False
        self._next_index = 0
        self._open_text: int | None = None
        self._open_tool: int | None = None  # OpenAI tool index of the open block
        self._tools: dict[int, _OpenToolBlock] = {}
        self._closed_tools: set[int] = set()
        self._buffered: dict[int, _OpenToolBlock] = {}
        self.finish_reason: str | None = None
        self.usage: Usage | None = None
        self._indexer = ToolCallIndexer()

    def _start(self) -> list[AnyStreamEvent]:
        self.started = True
        return [
            MessageStartEvent(
                message=MessagesResponse(
                    id=self.message_id,
                    model=self.model,
                    content=[],
                    stop_reason=None,
                    usage=AUsage(input_tokens=self.input_tokens, output_tokens=0),
                )
            )
        ]

    def _close_open(self) -> list[AnyStreamEvent]:
        out: list[AnyStreamEvent] = []
        if self._open_text is not None:
            out.append(ContentBlockStopEvent(index=self._open_text))
            self._open_text = None
        if self._open_tool is not None:
            blk = self._tools[self._open_tool]
            # The client parses the accumulated partial_json at block stop: refuse invalid JSON explicitly.
            _parse_tool_arguments("".join(blk.args), f"tool_use[{blk.block_index}].input")
            out.append(ContentBlockStopEvent(index=blk.block_index))
            self._closed_tools.add(self._open_tool)
            self._open_tool = None
        return out

    def feed(self, chunk: ChatCompletionChunk) -> list[AnyStreamEvent]:
        if self.finished:
            raise TranslationError("chunk received after stream finished")
        out: list[AnyStreamEvent] = [] if self.started else self._start()
        if chunk.usage is not None:
            self.usage = chunk.usage
        for choice in chunk.choices:
            if choice.index != 0:
                continue
            delta = choice.delta
            text = (delta.content or "") + (delta.refusal or "")
            if text:
                if self._open_text is None:
                    out.extend(self._close_open())
                    self._open_text = self._next_index
                    self._next_index += 1
                    out.append(ContentBlockStartEvent(index=self._open_text, content_block=ATextOut(text="")))
                out.append(ContentBlockDeltaEvent(index=self._open_text, delta=TextDelta(text=text)))
            for tc in delta.tool_calls or []:
                out.extend(self._tool_delta(tc))
            if choice.finish_reason is not None:
                self.finish_reason = choice.finish_reason
        return out

    def _tool_delta(self, tc: ToolCallDelta) -> list[AnyStreamEvent]:
        tc = self._indexer.normalize([tc])[0]
        name = tc.function.name if tc.function else None
        frag = tc.function.arguments if tc.function else None
        if self.tool_mode == "buffered":
            buf = self._buffered.get(tc.index)
            if buf is None:
                buf = _OpenToolBlock(
                    block_index=-1, id=tc.id or f"toolu_{uuid.uuid4().hex[:24]}", name=name or ""
                )
                self._buffered[tc.index] = buf
            if name and not buf.name:
                buf.name = name
            if frag:
                buf.args.append(frag)
            return []
        out: list[AnyStreamEvent] = []
        if tc.index in self._closed_tools:
            if frag or name:
                raise TranslationError("Upstream interleaved tool call deltas; use buffered tool mode.")
            return out
        blk = self._tools.get(tc.index)
        if blk is None:
            out.extend(self._close_open())
            blk = _OpenToolBlock(
                block_index=self._next_index, id=tc.id or f"toolu_{uuid.uuid4().hex[:24]}", name=name or ""
            )
            if not blk.name:
                raise TranslationError("Upstream tool call started without a function name.")
            self._next_index += 1
            self._tools[tc.index] = blk
            self._open_tool = tc.index
            out.append(
                ContentBlockStartEvent(
                    index=blk.block_index, content_block=AToolUseOut(id=blk.id, name=blk.name, input={})
                )
            )
        elif self._open_tool != tc.index:
            raise TranslationError("Upstream interleaved tool call deltas; use buffered tool mode.")
        if frag:
            blk.args.append(frag)
            out.append(ContentBlockDeltaEvent(index=blk.block_index, delta=InputJSONDelta(partial_json=frag)))
        return out

    def finish(self, *, usage: Usage | None = None) -> list[AnyStreamEvent]:
        """Close blocks and emit ``message_delta`` + ``message_stop``."""
        if self.finished:
            return []
        out: list[AnyStreamEvent] = [] if self.started else self._start()
        out.extend(self._close_open())
        for idx in sorted(self._buffered):
            buf = self._buffered[idx]
            if not buf.name:
                raise TranslationError("Upstream tool call has no function name.")
            _parse_tool_arguments("".join(buf.args), f"tool_use[{idx}].input")
            bi = self._next_index
            self._next_index += 1
            out.append(
                ContentBlockStartEvent(
                    index=bi, content_block=AToolUseOut(id=buf.id, name=buf.name, input={})
                )
            )
            joined = "".join(buf.args)
            if joined:
                out.append(ContentBlockDeltaEvent(index=bi, delta=InputJSONDelta(partial_json=joined)))
            out.append(ContentBlockStopEvent(index=bi))
        self._buffered.clear()
        final_usage = usage or self.usage
        out.append(
            MessageDeltaEvent(
                delta=MessageDeltaBody(stop_reason=finish_to_stop_reason(self.finish_reason) or "end_turn"),
                usage=MessageDeltaUsage(
                    output_tokens=final_usage.completion_tokens if final_usage else 0,
                    input_tokens=final_usage.prompt_tokens if final_usage else None,
                ),
            )
        )
        out.append(MessageStopEvent())
        self.finished = True
        return out


# --------------------------------------------------------------------------------------------------------
# Streaming: Anthropic events -> internal (OpenAI) chunks (used by the native Anthropic adapter)
# --------------------------------------------------------------------------------------------------------


class AnthropicStreamError(Exception):
    """An ``error`` event arrived in an Anthropic stream."""

    def __init__(self, error_type: str, message: str) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.message = message


class AnthropicToOpenAIStream:
    """Stateful translator from Anthropic stream events to OpenAI chunks."""

    def __init__(self, *, model: str) -> None:
        self.model = model
        self.id = f"chatcmpl-{uuid.uuid4().hex}"
        self._block_to_tool: dict[int, int] = {}
        self._next_tool = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.finish_reason: FinishReason | None = None
        self.started = False
        self.done = False

    def _chunk(self, delta: ChoiceDelta, finish: FinishReason | None = None) -> ChatCompletionChunk:
        return ChatCompletionChunk(
            id=self.id, model=self.model, choices=[ChunkChoice(index=0, delta=delta, finish_reason=finish)]
        )

    @property
    def usage(self) -> Usage:
        return Usage(
            prompt_tokens=self.input_tokens,
            completion_tokens=self.output_tokens,
            total_tokens=self.input_tokens + self.output_tokens,
        )

    def feed(self, event: AnyStreamEvent) -> list[ChatCompletionChunk]:
        if isinstance(event, ErrorEvent):
            raise AnthropicStreamError(event.error.type, event.error.message)
        if isinstance(event, PingEvent):
            return []
        if isinstance(event, MessageStartEvent):
            self.started = True
            u = event.message.usage
            self.input_tokens = (
                u.input_tokens + (u.cache_creation_input_tokens or 0) + (u.cache_read_input_tokens or 0)
            )
            self.output_tokens = u.output_tokens
            return [self._chunk(ChoiceDelta(role="assistant", content=""))]
        if not self.started:
            raise TranslationError("Anthropic stream did not start with message_start.")
        if isinstance(event, ContentBlockStartEvent):
            block = event.content_block
            if isinstance(block, AToolUseOut):
                tool_idx = self._next_tool
                self._next_tool += 1
                self._block_to_tool[event.index] = tool_idx
                return [
                    self._chunk(
                        ChoiceDelta(
                            tool_calls=[
                                ToolCallDelta(
                                    index=tool_idx,
                                    id=block.id,
                                    type="function",
                                    function=ToolCallFunctionDelta(name=block.name, arguments=""),
                                )
                            ]
                        )
                    )
                ]
            if block.text:
                return [self._chunk(ChoiceDelta(content=block.text))]
            return []
        if isinstance(event, ContentBlockDeltaEvent):
            d = event.delta
            if isinstance(d, TextDelta):
                return [self._chunk(ChoiceDelta(content=d.text))] if d.text else []
            if isinstance(d, InputJSONDelta):
                json_tool_idx = self._block_to_tool.get(event.index)
                if json_tool_idx is None:
                    raise TranslationError("input_json_delta for a block that is not a tool_use block.")
                if not d.partial_json:
                    return []
                return [
                    self._chunk(
                        ChoiceDelta(
                            tool_calls=[
                                ToolCallDelta(
                                    index=json_tool_idx,
                                    function=ToolCallFunctionDelta(arguments=d.partial_json),
                                )
                            ]
                        )
                    )
                ]
            return []
        if isinstance(event, ContentBlockStopEvent):
            return []
        if isinstance(event, MessageDeltaEvent):
            if event.usage.output_tokens is not None:
                self.output_tokens = event.usage.output_tokens
            if event.usage.input_tokens is not None:
                self.input_tokens = max(self.input_tokens, event.usage.input_tokens)
            finish = stop_reason_to_finish(event.delta.stop_reason)
            if finish is not None:
                self.finish_reason = finish
                return [self._chunk(ChoiceDelta(), finish)]
            return []
        # MessageStopEvent
        self.done = True
        return [ChatCompletionChunk(id=self.id, model=self.model, choices=[], usage=self.usage)]
