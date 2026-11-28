"""Capability vocabulary shared by the catalog and the routing engine."""

from __future__ import annotations

from enum import StrEnum


class CapabilityState(StrEnum):
    """How much we know about a model capability.

    ``verified`` is only ever set by a recorded probe (never by the bundled catalog). ``documented``
    means provider documentation (as read on the catalog's checked date) says it is supported.
    ``inferred`` comes from indirect evidence (e.g. a provider model listing's ``supported_parameters``).
    """

    VERIFIED = "verified"
    DOCUMENTED = "documented"
    INFERRED = "inferred"
    UNKNOWN = "unknown"
    UNSUPPORTED = "unsupported"


class Capability(StrEnum):
    CHAT = "chat"
    STREAMING = "streaming"
    TOOLS = "tools"
    TOOL_CHOICE = "tool_choice"  # forced tool use: tool_choice "required" or a named function
    PARALLEL_TOOLS = "parallel_tools"
    JSON_OBJECT = "json_object"
    JSON_SCHEMA = "json_schema"
    VISION = "vision"
    REASONING = "reasoning"
    EMBEDDINGS = "embeddings"
    #: continues a trailing assistant message (Anthropic-style "prefill") instead of starting a new turn
    ASSISTANT_PREFILL = "assistant_prefill"


class Lifecycle(StrEnum):
    ACTIVE = "active"
    PREVIEW = "preview"
    DEPRECATED = "deprecated"
    RETIRED = "retired"
    UNKNOWN = "unknown"


#: States that satisfy a required capability without the route opting in to unknowns.
TRUSTED_STATES = frozenset({CapabilityState.VERIFIED, CapabilityState.DOCUMENTED})
#: States accepted only when the route sets ``unknown_capability: allow``.
UNCERTAIN_STATES = frozenset({CapabilityState.INFERRED, CapabilityState.UNKNOWN})
