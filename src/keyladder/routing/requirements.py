"""Derive routing requirements from a normalized request."""

from __future__ import annotations

from dataclasses import dataclass

from keyladder.catalog.capabilities import Capability
from keyladder.protocol.openai_chat import (
    AssistantMessage,
    ChatCompletionRequest,
    NamedToolChoice,
    ResponseFormatJSONObject,
    ResponseFormatJSONSchema,
    ToolMessage,
    content_text,
    estimate_request_input_tokens,
    has_image_input,
)


@dataclass(frozen=True, slots=True)
class Requirements:
    tools: bool = False
    tool_choice_required: bool = False
    tool_choice_specific: str | None = None
    #: only set when the client explicitly asked for ``parallel_tool_calls: true``.
    parallel_tool_calls: bool = False
    json_object: bool = False
    json_schema: bool = False
    json_schema_strict: bool = False
    streaming: bool = False
    vision: bool = False
    reasoning: bool = False
    embeddings: bool = False
    #: the conversation ends with an assistant message the model must continue (prefill).
    assistant_prefill: bool = False
    #: conservative upper-bound-leaning estimate (``keyladder.protocol.tokens``), tool schemas included.
    estimated_input_tokens: int = 0
    requested_max_output: int | None = None

    def required_capabilities(self) -> tuple[Capability, ...]:
        """Capabilities a deployment must have, in a stable order."""
        if self.embeddings:
            return (Capability.EMBEDDINGS,)
        caps: list[Capability] = [Capability.CHAT]
        if self.streaming:
            caps.append(Capability.STREAMING)
        if self.tools:
            caps.append(Capability.TOOLS)
        if self.tool_choice_required or self.tool_choice_specific:
            caps.append(Capability.TOOL_CHOICE)
        if self.parallel_tool_calls:
            caps.append(Capability.PARALLEL_TOOLS)
        if self.json_object:
            caps.append(Capability.JSON_OBJECT)
        if self.json_schema:
            caps.append(Capability.JSON_SCHEMA)
        if self.vision:
            caps.append(Capability.VISION)
        if self.reasoning:
            caps.append(Capability.REASONING)
        if self.assistant_prefill:
            caps.append(Capability.ASSISTANT_PREFILL)
        return tuple(caps)


def derive_requirements(req: ChatCompletionRequest) -> Requirements:
    """Requirements implied by a chat request.

    * ``tools`` whenever the upstream body will carry tool material: tool definitions (even with
      ``tool_choice: "none"``), assistant ``tool_calls`` in the history, or ``tool`` messages. Hosts
      without tool support reject such bodies with a non-fallback 400.
    * ``assistant_prefill`` when the last message is an assistant message with text content.
    * ``reasoning`` when ``reasoning_effort`` is set to anything except ``"none"``.
    * ``vision`` when any user message has an image part.
    """
    history_tools = any(
        (isinstance(m, AssistantMessage) and m.tool_calls) or isinstance(m, ToolMessage) for m in req.messages
    )
    tools = bool(req.tools) or history_tools
    choosing = bool(req.tools) and req.tool_choice != "none"
    last = req.messages[-1]
    prefill = isinstance(last, AssistantMessage) and not last.tool_calls and bool(content_text(last.content))
    tc = req.tool_choice
    rf = req.response_format
    return Requirements(
        tools=tools,
        tool_choice_required=choosing and tc == "required",
        tool_choice_specific=tc.function.name if choosing and isinstance(tc, NamedToolChoice) else None,
        parallel_tool_calls=choosing and req.parallel_tool_calls is True,
        json_object=isinstance(rf, ResponseFormatJSONObject),
        json_schema=isinstance(rf, ResponseFormatJSONSchema),
        json_schema_strict=isinstance(rf, ResponseFormatJSONSchema) and bool(rf.json_schema.strict),
        streaming=req.is_stream,
        vision=has_image_input(req),
        reasoning=req.reasoning_effort is not None and req.reasoning_effort != "none",
        estimated_input_tokens=estimate_request_input_tokens(req),
        requested_max_output=req.effective_max_output(),
        assistant_prefill=prefill,
    )


def embeddings_requirements(estimated_input_tokens: int) -> Requirements:
    return Requirements(embeddings=True, estimated_input_tokens=estimated_input_tokens)
