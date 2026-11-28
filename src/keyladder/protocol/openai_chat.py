"""OpenAI Chat Completions protocol models (the gateway's internal, normalized request shape).

Supported subset is documented field-by-field in docs/compatibility.md. Key policies:

* Unknown **top-level** request fields are rejected with ``unsupported_parameter`` naming the field, unless
  listed in the passthrough allowlist (``DEFAULT_PASSTHROUGH_FIELDS``, configurable per call). Passthrough
  fields are kept out of the validated model and stored on ``ChatCompletionRequest.passthrough``; adapters
  decide per provider profile whether to forward or drop them (and record that as an adjustment).
* Unknown fields whose value is JSON ``null`` are treated as absent (SDKs commonly send explicit nulls).
* Unknown fields inside messages/tools are rejected (``unsupported_parameter`` with a dotted path), except
  null-valued keys and an empty ``annotations`` list on assistant messages (echoed back by SDKs).
* ``n`` other than 1 is rejected with ``unsupported_parameter``.
* Input limits (``InputLimits``) are enforced after schema validation (``request_too_large``).

Response and chunk models allow extra fields (``extra="allow"``) so provider-specific additions (for
example ``reasoning_content``) pass through unchanged, while known fields are type-checked.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError

from keyladder.protocol.errors import ProtocolError
from keyladder.protocol.tokens import (
    IMAGE_TOKENS,
    MESSAGE_OVERHEAD_TOKENS,
    REQUEST_OVERHEAD_TOKENS,
    estimate_json_tokens,
    estimate_text_tokens,
)

# --------------------------------------------------------------------------------------------------------
# Base classes
# --------------------------------------------------------------------------------------------------------


class _Strict(BaseModel):
    """Client-request model: unknown fields forbidden and no type coercion (``"stream": "yes"``,
    ``"n": "1"`` or ``"max_tokens": 10.0`` are rejected; JSON integers are still accepted as floats)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True, serialize_by_alias=True, strict=True)


class _Open(BaseModel):
    """Upstream/response-side model: known fields validated, unknown fields preserved."""

    model_config = ConfigDict(extra="allow", populate_by_name=True, serialize_by_alias=True)


# --------------------------------------------------------------------------------------------------------
# Request: messages
# --------------------------------------------------------------------------------------------------------


class TextPart(_Strict):
    type: Literal["text"]
    text: str


class ImageURL(_Strict):
    #: only ``https:`` URLs and ``data:`` URLs (never ``file:``/``http:``/other schemes)
    url: str = Field(min_length=1, pattern=r"^(https://|data:)")
    detail: Literal["auto", "low", "high"] | None = None


class ImageURLPart(_Strict):
    type: Literal["image_url"]
    image_url: ImageURL


UserContentPart = Annotated[TextPart | ImageURLPart, Field(discriminator="type")]


#: OpenAI's rule: 1-64 characters without whitespace or any of ``<|\/>`` (unicode and dots allowed).
#: Providers needing a stricter rule drop the field per profile (``drop_params: [messages[].name]``).
MessageName = Annotated[str, Field(pattern=r"^[^\s<|\\/>]{1,64}$")]


class SystemMessage(_Strict):
    role: Literal["system"]
    content: str | Annotated[list[TextPart], Field(min_length=1)]
    name: MessageName | None = None


class DeveloperMessage(_Strict):
    role: Literal["developer"]
    content: str | Annotated[list[TextPart], Field(min_length=1)]
    name: MessageName | None = None


class UserMessage(_Strict):
    role: Literal["user"]
    content: str | Annotated[list[UserContentPart], Field(min_length=1)]
    name: MessageName | None = None


class FunctionCall(_Strict):
    name: str = Field(min_length=1)
    arguments: str


class ToolCall(_Strict):
    id: str = Field(min_length=1)
    type: Literal["function"] = "function"
    function: FunctionCall


class AssistantMessage(_Strict):
    role: Literal["assistant"]
    content: str | list[TextPart] | None = None
    tool_calls: list[ToolCall] | None = None
    name: MessageName | None = None
    refusal: str | None = None


class ToolMessage(_Strict):
    role: Literal["tool"]
    content: str | list[TextPart]
    tool_call_id: str = Field(min_length=1)


Message = Annotated[
    SystemMessage | DeveloperMessage | UserMessage | AssistantMessage | ToolMessage,
    Field(discriminator="role"),
]

# --------------------------------------------------------------------------------------------------------
# Request: tools, response format, options
# --------------------------------------------------------------------------------------------------------


class FunctionDefinition(_Strict):
    name: str = Field(pattern=r"^[A-Za-z0-9_.\-]{1,64}$")
    description: str | None = None
    parameters: dict[str, Any] | None = None
    strict: bool | None = None


class ToolDefinition(_Strict):
    type: Literal["function"]
    function: FunctionDefinition


class NamedToolChoiceFunction(_Strict):
    name: str = Field(min_length=1)


class NamedToolChoice(_Strict):
    type: Literal["function"]
    function: NamedToolChoiceFunction


ToolChoice = Literal["none", "auto", "required"] | NamedToolChoice


class ResponseFormatText(_Strict):
    type: Literal["text"]


class ResponseFormatJSONObject(_Strict):
    type: Literal["json_object"]


class JSONSchemaSpec(_Strict):
    name: str = Field(pattern=r"^[A-Za-z0-9_\-]{1,64}$")
    description: str | None = None
    schema_: dict[str, Any] | None = Field(default=None, alias="schema")
    strict: bool | None = None


class ResponseFormatJSONSchema(_Strict):
    type: Literal["json_schema"]
    json_schema: JSONSchemaSpec


ResponseFormat = Annotated[
    ResponseFormatText | ResponseFormatJSONObject | ResponseFormatJSONSchema,
    Field(discriminator="type"),
]


class StreamOptions(_Strict):
    include_usage: bool | None = None


class KeyladderOptions(_Strict):
    """Request-level routing overrides (``keyladder`` extension field). They can only narrow routing."""

    provider: str | None = Field(default=None, min_length=1, max_length=64)
    max_attempts: int | None = Field(default=None, ge=1, le=10)
    fallback: bool | None = None
    free_only: bool | None = None


ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh"]


class ChatCompletionRequest(_Strict):
    model: str = Field(min_length=1, max_length=256)
    messages: list[Message] = Field(min_length=1)
    tools: list[ToolDefinition] | None = None
    tool_choice: ToolChoice | None = None
    parallel_tool_calls: bool | None = None
    response_format: ResponseFormat | None = None
    stream: bool | None = None
    stream_options: StreamOptions | None = None
    max_tokens: int | None = Field(default=None, ge=1)
    max_completion_tokens: int | None = Field(default=None, ge=1)
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, ge=0, le=1)
    stop: str | list[str] | None = None
    seed: int | None = None
    n: int | None = None
    presence_penalty: float | None = Field(default=None, ge=-2, le=2)
    frequency_penalty: float | None = Field(default=None, ge=-2, le=2)
    logprobs: bool | None = None
    top_logprobs: int | None = Field(default=None, ge=0, le=20)
    user: str | None = Field(default=None, max_length=256)
    metadata: dict[str, str] | None = None
    reasoning_effort: ReasoningEffort | None = None
    keyladder: KeyladderOptions | None = None

    _passthrough: dict[str, Any] = PrivateAttr(default_factory=dict)

    @property
    def passthrough(self) -> dict[str, Any]:
        """Allowlisted unknown fields, forwarded verbatim by adapters whose profile permits them."""
        return self._passthrough

    @property
    def is_stream(self) -> bool:
        return bool(self.stream)

    @property
    def wants_stream_usage(self) -> bool:
        return bool(self.stream and self.stream_options and self.stream_options.include_usage)

    def effective_max_output(self) -> int | None:
        """``max_completion_tokens`` wins over the legacy ``max_tokens``."""
        return self.max_completion_tokens if self.max_completion_tokens is not None else self.max_tokens

    def stop_list(self) -> list[str]:
        if self.stop is None:
            return []
        return [self.stop] if isinstance(self.stop, str) else list(self.stop)

    def with_passthrough(self, passthrough: Mapping[str, Any]) -> ChatCompletionRequest:
        clone = self.model_copy(deep=True)
        clone._passthrough = dict(passthrough)
        return clone


# --------------------------------------------------------------------------------------------------------
# Request parsing / validation
# --------------------------------------------------------------------------------------------------------

#: Unknown top-level fields that are carried to adapters instead of rejected. Kept deliberately small:
#: ``logit_bias`` (sampling bias, no cost/privacy implications) and ``top_k`` (set by the Anthropic
#: translator; widely supported by OpenAI-compatible open-model hosts).
DEFAULT_PASSTHROUGH_FIELDS: frozenset[str] = frozenset({"logit_bias", "top_k"})

_REQUEST_FIELDS = frozenset(ChatCompletionRequest.model_fields) | {
    f.alias for f in ChatCompletionRequest.model_fields.values() if f.alias
}


@dataclass(frozen=True)
class InputLimits:
    """Configurable request-size limits (all inclusive)."""

    max_messages: int = 2000
    max_total_chars: int = 4_000_000
    max_tools: int = 128
    max_schema_depth: int = 24
    max_schema_bytes: int = 100_000
    max_image_parts: int = 32
    max_stop_sequences: int = 4
    max_metadata_pairs: int = 16
    max_tool_calls_per_message: int = 128


DEFAULT_LIMITS = InputLimits()


def _loc_to_param(loc: tuple[int | str, ...]) -> str:
    out = ""
    for part in loc:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            # Pydantic adds union-member tags (e.g. "user", "function-after[...]"); keep them out of paths.
            if part in {"system", "developer", "user", "assistant", "tool", "text", "image_url"} and out:
                continue
            if part.startswith(("str", "list[", "function-", "json_", "literal[")):
                continue
            out += f".{part}" if out else part
    return out


def validation_error_to_protocol(exc: ValidationError, *, prefix: str = "") -> ProtocolError:
    """Map the first pydantic error to a stable client-facing ProtocolError."""
    errors = exc.errors(include_url=False, include_input=False)
    # Prefer the most specific explanation: unknown fields / unsupported union tags over type mismatches
    # produced by the other members of a ``str | list[...]`` union.
    priority = {"extra_forbidden": 0, "union_tag_invalid": 1, "union_tag_not_found": 1}
    err = min(errors, key=lambda e: priority.get(e.get("type", ""), 9))
    loc = tuple(err.get("loc", ()))
    param = _loc_to_param(loc)
    if prefix:
        param = f"{prefix}.{param}" if param else prefix
    etype = err.get("type", "")
    if etype == "extra_forbidden":
        return ProtocolError("unsupported_parameter", f"Unsupported parameter: '{param}'.", param=param)
    if etype in {"union_tag_invalid", "union_tag_not_found"}:
        ctx = err.get("ctx") or {}
        tag = ctx.get("tag")
        msg = f"Unsupported value for '{param}'" + (f": '{tag}'." if tag else ".")
        return ProtocolError("unsupported_feature", msg, param=param)
    return ProtocolError(
        "invalid_request", f"Invalid value for '{param}': {err.get('msg', 'invalid')}.", param=param
    )


def _clean_message(raw: Any) -> Any:
    if not isinstance(raw, dict):
        return raw
    cleaned = {k: v for k, v in raw.items() if v is not None}
    if cleaned.get("role") == "assistant" and cleaned.get("annotations") == []:
        cleaned.pop("annotations")
    return cleaned


TOO_DEEP = "Request nesting is too deep."


def parse_chat_request(
    data: Any,
    *,
    limits: InputLimits = DEFAULT_LIMITS,
    passthrough_fields: frozenset[str] = DEFAULT_PASSTHROUGH_FIELDS,
) -> ChatCompletionRequest:
    """Validate a decoded JSON body into a ``ChatCompletionRequest`` or raise ``ProtocolError``.

    Hostile nesting never escapes as ``RecursionError``: it is ``request_too_large``.
    """
    try:
        return _parse_chat_request(data, limits=limits, passthrough_fields=passthrough_fields)
    except RecursionError:
        raise ProtocolError("request_too_large", TOO_DEEP) from None


def _parse_chat_request(
    data: Any,
    *,
    limits: InputLimits,
    passthrough_fields: frozenset[str],
) -> ChatCompletionRequest:
    if not isinstance(data, dict):
        raise ProtocolError("invalid_request", "Request body must be a JSON object.")
    known: dict[str, Any] = {}
    passthrough: dict[str, Any] = {}
    for key, value in data.items():
        if not isinstance(key, str):
            raise ProtocolError("invalid_request", "Request keys must be strings.")
        if key in _REQUEST_FIELDS:
            known[key] = value
        elif value is None:
            continue
        elif key in passthrough_fields:
            passthrough[key] = value
        else:
            raise ProtocolError("unsupported_parameter", f"Unsupported parameter: '{key}'.", param=key)
    if isinstance(known.get("messages"), list):
        known["messages"] = [_clean_message(m) for m in known["messages"]]
    try:
        req = ChatCompletionRequest.model_validate(known)
    except ValidationError as exc:
        raise validation_error_to_protocol(exc) from None
    req._passthrough = passthrough
    _check_semantics(req)
    check_limits(req, limits)
    return req


def _check_semantics(req: ChatCompletionRequest) -> None:
    if req.n is not None and req.n != 1:
        raise ProtocolError("unsupported_parameter", "Only n=1 is supported.", param="n")
    if req.top_logprobs is not None and not req.logprobs:
        raise ProtocolError("invalid_request", "top_logprobs requires logprobs=true.", param="top_logprobs")
    if req.stream_options is not None and not req.stream:
        raise ProtocolError("invalid_request", "stream_options requires stream=true.", param="stream_options")
    tool_names = {t.function.name for t in req.tools or []}
    if len(tool_names) != len(req.tools or []):
        raise ProtocolError("invalid_request", "Tool names must be unique.", param="tools")
    if req.tool_choice is not None and req.tool_choice != "none" and not req.tools:
        raise ProtocolError("invalid_request", "tool_choice requires tools.", param="tool_choice")
    if isinstance(req.tool_choice, NamedToolChoice) and req.tool_choice.function.name not in tool_names:
        raise ProtocolError(
            "invalid_request",
            "tool_choice names a tool that is not defined.",
            param="tool_choice.function.name",
        )
    if req.parallel_tool_calls is not None and not req.tools:
        raise ProtocolError(
            "invalid_request", "parallel_tool_calls requires tools.", param="parallel_tool_calls"
        )
    if (
        isinstance(req.response_format, ResponseFormatJSONSchema)
        and req.response_format.json_schema.schema_ is None
    ):
        raise ProtocolError(
            "invalid_request", "response_format.json_schema.schema is required.", param="response_format"
        )
    seen_call_ids: set[str] = set()
    for i, msg in enumerate(req.messages):
        if isinstance(msg, AssistantMessage):
            for call in msg.tool_calls or []:
                seen_call_ids.add(call.id)
        elif isinstance(msg, ToolMessage) and msg.tool_call_id not in seen_call_ids:
            raise ProtocolError(
                "invalid_request",
                "Tool message references a tool_call_id not issued by an earlier assistant message.",
                param=f"messages[{i}].tool_call_id",
            )


def _schema_depth(value: Any, limit: int | None = None) -> int:
    """Nesting depth (objects count one level; lists nest their items). Iterative, and stops early once
    ``limit`` is exceeded, so hostile depth can never raise ``RecursionError``."""
    best = 0
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        v, d = stack.pop()
        if isinstance(v, dict):
            best = max(best, d + 1)
            stack.extend((c, d + 1) for c in v.values())
        elif isinstance(v, list):
            best = max(best, d)
            stack.extend((c, d + 1) for c in v)
        else:
            best = max(best, d)
        if limit is not None and best > limit:
            return best
    return best


def _check_schema(schema: Any, limits: InputLimits, param: str) -> None:
    if schema is None:
        return
    if _schema_depth(schema, limits.max_schema_depth) > limits.max_schema_depth:
        raise ProtocolError(
            "request_too_large", f"Schema nesting exceeds depth {limits.max_schema_depth}.", param=param
        )
    size = len(json.dumps(schema, separators=(",", ":"), default=str))
    if size > limits.max_schema_bytes:
        raise ProtocolError(
            "request_too_large", f"Schema exceeds {limits.max_schema_bytes} bytes.", param=param
        )


def check_limits(req: ChatCompletionRequest, limits: InputLimits = DEFAULT_LIMITS) -> None:
    """Enforce ``InputLimits`` (raises ``ProtocolError('request_too_large')``)."""
    if len(req.messages) > limits.max_messages:
        raise ProtocolError("request_too_large", f"At most {limits.max_messages} messages.", param="messages")
    if req.tools and len(req.tools) > limits.max_tools:
        raise ProtocolError("request_too_large", f"At most {limits.max_tools} tools.", param="tools")
    stops = req.stop_list()
    if len(stops) > limits.max_stop_sequences:
        raise ProtocolError(
            "invalid_request", f"At most {limits.max_stop_sequences} stop sequences.", param="stop"
        )
    if req.metadata and len(req.metadata) > limits.max_metadata_pairs:
        raise ProtocolError(
            "invalid_request", f"At most {limits.max_metadata_pairs} metadata pairs.", param="metadata"
        )
    total_chars = 0
    images = 0
    for i, msg in enumerate(req.messages):
        for part in iter_message_parts(msg):
            if isinstance(part, ImageURLPart):
                images += 1
                total_chars += len(part.image_url.url)
            else:
                total_chars += len(part.text)
        if isinstance(msg, AssistantMessage) and msg.tool_calls:
            if len(msg.tool_calls) > limits.max_tool_calls_per_message:
                raise ProtocolError(
                    "request_too_large", "Too many tool calls.", param=f"messages[{i}].tool_calls"
                )
            for call in msg.tool_calls:
                total_chars += len(call.function.arguments) + len(call.function.name)
    for i, tool in enumerate(req.tools or []):
        _check_schema(tool.function.parameters, limits, f"tools[{i}].function.parameters")
        total_chars += len(tool.function.description or "")
    if isinstance(req.response_format, ResponseFormatJSONSchema):
        _check_schema(req.response_format.json_schema.schema_, limits, "response_format.json_schema.schema")
    if images > limits.max_image_parts:
        raise ProtocolError(
            "request_too_large", f"At most {limits.max_image_parts} images.", param="messages"
        )
    if total_chars > limits.max_total_chars:
        raise ProtocolError(
            "request_too_large",
            f"Total content exceeds {limits.max_total_chars} characters.",
            param="messages",
        )


# --------------------------------------------------------------------------------------------------------
# Request helpers
# --------------------------------------------------------------------------------------------------------

AnyMessage = SystemMessage | DeveloperMessage | UserMessage | AssistantMessage | ToolMessage


def iter_message_parts(msg: AnyMessage) -> Iterator[TextPart | ImageURLPart]:
    content = msg.content
    if content is None:
        return
    if isinstance(content, str):
        yield TextPart(type="text", text=content)
        return
    yield from content


def content_text(content: str | Iterable[TextPart | ImageURLPart] | None, sep: str = "") -> str:
    """Concatenate text parts (images ignored)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return sep.join(p.text for p in content if isinstance(p, TextPart))


def has_image_input(req: ChatCompletionRequest) -> bool:
    return any(
        isinstance(p, ImageURLPart)
        for m in req.messages
        if isinstance(m, UserMessage)
        for p in iter_message_parts(m)
    )


def estimate_request_input_tokens(req: ChatCompletionRequest) -> int:
    """Conservative input-token estimate (see ``keyladder.protocol.tokens``), including tool schemas."""
    total = REQUEST_OVERHEAD_TOKENS
    for msg in req.messages:
        total += MESSAGE_OVERHEAD_TOKENS
        for part in iter_message_parts(msg):
            total += IMAGE_TOKENS if isinstance(part, ImageURLPart) else estimate_text_tokens(part.text)
        if isinstance(msg, AssistantMessage):
            for call in msg.tool_calls or []:
                total += (
                    4
                    + estimate_text_tokens(call.function.name)
                    + estimate_text_tokens(call.function.arguments)
                )
    for tool in req.tools or []:
        total += 4 + estimate_json_tokens(tool.model_dump(mode="json", exclude_none=True))
    if isinstance(req.response_format, ResponseFormatJSONSchema):
        total += estimate_json_tokens(req.response_format.json_schema.schema_)
    return total


def request_to_upstream_body(req: ChatCompletionRequest) -> dict[str, Any]:
    """Serialize a validated request to an OpenAI-shaped JSON dict (gateway-only fields removed)."""
    body = req.model_dump(mode="json", exclude_none=True, exclude={"keyladder"})
    for msg in body["messages"]:
        if msg.get("role") == "assistant" and "content" not in msg:
            msg["content"] = None
    return body


# --------------------------------------------------------------------------------------------------------
# Responses
# --------------------------------------------------------------------------------------------------------

FinishReason = Literal["stop", "length", "tool_calls", "content_filter", "function_call"]

#: Non-standard finish reasons seen from OpenAI-compatible hosts, normalized to the standard set.
FINISH_REASON_ALIASES: dict[str, FinishReason] = {
    "stop": "stop",
    "eos": "stop",
    "end_turn": "stop",
    "stop_sequence": "stop",
    "length": "length",
    "max_tokens": "length",
    "model_length": "length",
    "tool_calls": "tool_calls",
    "tool_use": "tool_calls",
    "function_call": "function_call",
    "content_filter": "content_filter",
    "safety": "content_filter",
}


class Usage(_Open):
    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)
    prompt_tokens_details: dict[str, Any] | None = None
    completion_tokens_details: dict[str, Any] | None = None


class ResponseFunctionCall(_Open):
    name: str
    arguments: str


class ResponseToolCall(_Open):
    id: str
    type: Literal["function"] = "function"
    function: ResponseFunctionCall


class ResponseMessage(_Open):
    role: Literal["assistant"] = "assistant"
    content: str | None = None
    tool_calls: list[ResponseToolCall] | None = None
    refusal: str | None = None


class Choice(_Open):
    index: int = 0
    message: ResponseMessage
    finish_reason: FinishReason | None = None
    logprobs: Any = None


def _now() -> int:
    return int(time.time())


class ChatCompletion(_Open):
    id: str = Field(default_factory=lambda: f"chatcmpl-{uuid.uuid4().hex}")
    object: Literal["chat.completion"] = "chat.completion"
    created: int = Field(default_factory=_now)
    model: str
    choices: list[Choice] = Field(min_length=1)
    usage: Usage | None = None
    system_fingerprint: str | None = None


class ToolCallFunctionDelta(_Open):
    name: str | None = None
    arguments: str | None = None


class ToolCallDelta(_Open):
    index: int
    id: str | None = None
    type: Literal["function"] | None = None
    function: ToolCallFunctionDelta | None = None


class ChoiceDelta(_Open):
    role: Literal["assistant"] | None = None
    content: str | None = None
    tool_calls: list[ToolCallDelta] | None = None
    refusal: str | None = None


class ChunkChoice(_Open):
    index: int = 0
    delta: ChoiceDelta = Field(default_factory=ChoiceDelta)
    finish_reason: FinishReason | None = None
    logprobs: Any = None


class ChatCompletionChunk(_Open):
    id: str
    object: Literal["chat.completion.chunk"] = "chat.completion.chunk"
    created: int = Field(default_factory=_now)
    model: str
    choices: list[ChunkChoice] = Field(default_factory=list)
    usage: Usage | None = None
    system_fingerprint: str | None = None

    @property
    def is_usage_only(self) -> bool:
        return not self.choices and self.usage is not None


def dump_completion(resp: ChatCompletion) -> dict[str, Any]:
    """Wire JSON for a completion: nulls dropped except ``message.content`` / ``finish_reason``."""
    body = resp.model_dump(mode="json", exclude_none=True)
    for raw, choice in zip(body["choices"], resp.choices, strict=True):
        raw.setdefault("finish_reason", choice.finish_reason)
        raw["message"].setdefault("content", None)
    return body


def dump_chunk(chunk: ChatCompletionChunk) -> dict[str, Any]:
    """Wire JSON for a chunk: nulls dropped except ``finish_reason`` (and ``delta`` always present)."""
    body = chunk.model_dump(mode="json", exclude_none=True)
    for raw in body.get("choices", []):
        raw.setdefault("finish_reason", None)
        raw.setdefault("delta", {})
    return body


# --------------------------------------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------------------------------------


class ErrorDetail(_Open):
    message: str
    type: str
    param: str | None = None
    code: str | None = None


class ErrorResponse(_Open):
    error: ErrorDetail


# --------------------------------------------------------------------------------------------------------
# Stream accumulation
# --------------------------------------------------------------------------------------------------------


#: Sentinel index for a tool-call delta that arrived without ``index`` (assigned by ``ToolCallIndexer``).
MISSING_TOOL_INDEX = -1


class ToolCallIndexer:
    """Stream-level normalizer for tool-call delta indices.

    Some OpenAI-compatible hosts omit ``index`` (each complete call arrives in its own chunk) or reuse
    index 0 for every call. A delta continues the current call at its (upstream) index unless it is
    evidently the start of another call:

    * it carries an ``id`` that differs from the current call's id, or an ``id`` while the current call
      has none but already has arguments;
    * it carries a function ``name`` different from the current call's name (with or without an id);
    * it carries the same ``name`` again, or an argument fragment starting with ``{``, while the current
      call's arguments already form a complete JSON object (two parallel calls of the same function);
    * a delta whose ``id`` was seen before always maps back to that call.

    A delta without ``index`` (``MISSING_TOOL_INDEX``) is judged against the most recent call. Well-formed
    streams pass through unchanged, so applying the indexer twice is harmless.
    """

    def __init__(self) -> None:
        self._by_orig: dict[int, int] = {}
        self._ids: dict[int, str] = {}
        self._names: dict[int, str] = {}
        self._args: dict[int, list[str]] = {}
        self._id_to_out: dict[str, int] = {}
        self._next = 0
        self._last: int | None = None

    def _new(self) -> int:
        idx = self._next
        self._next += 1
        return idx

    def _complete_object(self, idx: int) -> bool:
        parts = self._args.get(idx)
        if not parts:
            return False
        try:
            return isinstance(json.loads("".join(parts)), dict)
        except (ValueError, RecursionError):
            return False

    def _starts_new(self, cur: int, tc: ToolCallDelta, name: str | None, frag: str | None) -> bool:
        cur_id = self._ids.get(cur)
        cur_name = self._names.get(cur)
        if tc.id and cur_id and tc.id != cur_id:
            return True
        if tc.id and not cur_id and self._args.get(cur):
            return True
        if name and cur_name and name != cur_name:
            return True
        if name and cur_name and name == cur_name and self._complete_object(cur):
            return True
        return bool(frag and frag.lstrip().startswith("{") and self._complete_object(cur))

    def normalize(self, calls: list[ToolCallDelta]) -> list[ToolCallDelta]:
        out: list[ToolCallDelta] = []
        for tc in calls:
            name = tc.function.name if tc.function else None
            frag = tc.function.arguments if tc.function else None
            if tc.id and tc.id in self._id_to_out:
                idx = self._id_to_out[tc.id]
            else:
                cur = self._last if tc.index == MISSING_TOOL_INDEX else self._by_orig.get(tc.index)
                starts = cur is None or self._starts_new(cur, tc, name, frag)
                idx = self._new() if starts or cur is None else cur
            if tc.index != MISSING_TOOL_INDEX:
                self._by_orig[tc.index] = idx
            self._next = max(self._next, idx + 1)
            if tc.id and idx not in self._ids:
                self._ids[idx] = tc.id
                self._id_to_out[tc.id] = idx
            if name and idx not in self._names:
                self._names[idx] = name
            if frag:
                self._args.setdefault(idx, []).append(frag)
            self._last = idx
            out.append(tc if tc.index == idx else tc.model_copy(update={"index": idx}))
        return out


@dataclass
class _ToolCallBuf:
    id: str | None = None
    name: str = ""
    parts: list[str] = field(default_factory=list)

    @property
    def arguments(self) -> str:
        return "".join(self.parts)


class ChatStreamAccumulator:
    """Assemble a stream of chunks into a ``ChatCompletion`` (single choice, index 0).

    Tool-call deltas are merged by ``index``: the first non-empty ``id`` and ``name`` win, ``arguments``
    fragments are concatenated in arrival order.
    """

    def __init__(self) -> None:
        self.id: str | None = None
        self.model: str | None = None
        self.created: int | None = None
        self.content_parts: list[str] = []
        self.refusal_parts: list[str] = []
        self.tool_calls: dict[int, _ToolCallBuf] = {}
        self.finish_reason: FinishReason | None = None
        self.usage: Usage | None = None
        self.chunk_count = 0
        self._indexer = ToolCallIndexer()

    def add(self, chunk: ChatCompletionChunk) -> None:
        self.chunk_count += 1
        self.id = self.id or chunk.id
        self.model = self.model or chunk.model
        self.created = self.created or chunk.created
        if chunk.usage is not None:
            self.usage = chunk.usage
        for choice in chunk.choices:
            if choice.index != 0:
                continue
            delta = choice.delta
            if delta.content:
                self.content_parts.append(delta.content)
            if delta.refusal:
                self.refusal_parts.append(delta.refusal)
            for tc in self._indexer.normalize(delta.tool_calls or []):
                buf = self.tool_calls.setdefault(tc.index, _ToolCallBuf())
                if tc.id and not buf.id:
                    buf.id = tc.id
                if tc.function is not None:
                    if tc.function.name and not buf.name:
                        buf.name = tc.function.name
                    if tc.function.arguments:
                        buf.parts.append(tc.function.arguments)  # list + join: linear (N9)
            if choice.finish_reason is not None:
                self.finish_reason = choice.finish_reason

    @property
    def content(self) -> str:
        return "".join(self.content_parts)

    def assembled_tool_calls(self) -> list[ResponseToolCall]:
        out: list[ResponseToolCall] = []
        for idx in sorted(self.tool_calls):
            buf = self.tool_calls[idx]
            out.append(
                ResponseToolCall(
                    id=buf.id or f"call_{idx}",
                    function=ResponseFunctionCall(name=buf.name, arguments=buf.arguments),
                )
            )
        return out

    def result(self) -> ChatCompletion:
        calls = self.assembled_tool_calls()
        msg = ResponseMessage(
            content=self.content if self.content_parts else None,
            tool_calls=calls or None,
            refusal="".join(self.refusal_parts) if self.refusal_parts else None,
        )
        return ChatCompletion(
            id=self.id or f"chatcmpl-{uuid.uuid4().hex}",
            created=self.created or _now(),
            model=self.model or "",
            choices=[Choice(index=0, message=msg, finish_reason=self.finish_reason)],
            usage=self.usage,
        )


# --------------------------------------------------------------------------------------------------------
# Embeddings (passthrough subset)
# --------------------------------------------------------------------------------------------------------


class EmbeddingsRequest(_Strict):
    model: str = Field(min_length=1, max_length=256)
    input: str | list[str] | list[int] | list[list[int]]
    encoding_format: Literal["float", "base64"] | None = None
    dimensions: int | None = Field(default=None, ge=1)
    user: str | None = None


class Embedding(_Open):
    object: Literal["embedding"] = "embedding"
    index: int
    embedding: list[float] | str


class EmbeddingsUsage(_Open):
    prompt_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)


class EmbeddingsResponse(_Open):
    object: Literal["list"] = "list"
    data: list[Embedding]
    model: str
    usage: EmbeddingsUsage | None = None
