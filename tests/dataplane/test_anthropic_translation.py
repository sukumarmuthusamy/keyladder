from __future__ import annotations

import json

import pytest

from keyladder.protocol.anthropic_messages import (
    AnthropicStreamError,
    AnthropicToOpenAIStream,
    ContentBlockDeltaEvent,
    ContentBlockStartEvent,
    ContentBlockStopEvent,
    MessageDeltaEvent,
    MessageStartEvent,
    MessageStopEvent,
    OpenAIToAnthropicStream,
    anthropic_response_to_internal,
    anthropic_to_internal,
    internal_response_to_anthropic,
    internal_to_anthropic_request,
    parse_messages_request,
    parse_stream_event,
)
from keyladder.protocol.errors import ProtocolError, TranslationError
from keyladder.protocol.openai_chat import (
    AssistantMessage,
    ChatCompletionChunk,
    ChatStreamAccumulator,
    SystemMessage,
    ToolMessage,
    UserMessage,
    parse_chat_request,
)
from keyladder.protocol.sse import SSEEvent

TOOLS = [
    {
        "name": "get_weather",
        "description": "w",
        "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}},
    }
]


def amsg(**kw):  # type: ignore[no-untyped-def]
    base = {"model": "claude-x", "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]}
    base.update(kw)
    return parse_messages_request(base)


def test_request_translation_full_tool_loop_preserves_ids() -> None:
    req = amsg(
        system=[{"type": "text", "text": "be brief", "cache_control": {"type": "ephemeral"}}],
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "weather?"},
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"},
                    },
                ],
            },
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "checking"},
                    {"type": "tool_use", "id": "toolu_A", "name": "get_weather", "input": {"city": "Paris"}},
                    {"type": "tool_use", "id": "toolu_B", "name": "get_weather", "input": {"city": "Rome"}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_A", "content": "sunny"},
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_B",
                        "content": [{"type": "text", "text": "rain"}],
                        "is_error": True,
                    },
                    {"type": "text", "text": "thanks"},
                ],
            },
        ],
        tools=TOOLS,
        tool_choice={"type": "any", "disable_parallel_tool_use": True},
        stop_sequences=["END"],
        temperature=0.3,
        top_p=0.9,
        top_k=5,
        stream=True,
        metadata={"user_id": "u1"},
    )
    internal, report = anthropic_to_internal(req)
    assert report.ignored == ["system.cache_control"]
    m = internal.messages
    assert isinstance(m[0], SystemMessage) and isinstance(m[1], UserMessage)
    assert isinstance(m[2], AssistantMessage) and m[2].content == "checking"
    assert [c.id for c in m[2].tool_calls or []] == ["toolu_A", "toolu_B"]
    assert json.loads((m[2].tool_calls or [])[0].function.arguments) == {"city": "Paris"}
    assert isinstance(m[3], ToolMessage) and m[3].tool_call_id == "toolu_A" and m[3].content == "sunny"
    assert isinstance(m[4], ToolMessage) and m[4].content == "[tool error] rain"
    assert isinstance(m[5], UserMessage)
    assert internal.tool_choice == "required" and internal.parallel_tool_calls is False
    assert internal.stop == ["END"] and internal.user == "u1" and internal.passthrough == {"top_k": 5}
    assert internal.wants_stream_usage and internal.max_tokens == 100

    # and back to Anthropic: ids, ordering and tool_result placement survive
    body, adj = internal_to_anthropic_request(internal, upstream_model="claude-x")
    assert adj == []
    assert body["system"] == [{"type": "text", "text": "be brief"}]
    assert body["messages"][1]["content"][1] == {
        "type": "tool_use",
        "id": "toolu_A",
        "name": "get_weather",
        "input": {"city": "Paris"},
    }
    last = body["messages"][2]
    assert last["role"] == "user"
    assert [b["type"] for b in last["content"]] == ["tool_result", "tool_result", "text"]
    assert last["content"][1]["tool_use_id"] == "toolu_B"
    assert body["tool_choice"] == {"type": "any", "disable_parallel_tool_use": True}
    assert body["top_k"] == 5 and body["stop_sequences"] == ["END"] and body["metadata"] == {"user_id": "u1"}
    assert body["messages"][0]["content"][1]["source"] == {
        "type": "base64",
        "media_type": "image/png",
        "data": "AAAA",
    }


@pytest.mark.parametrize(
    ("data", "code"),
    [
        ({"thinking": {"type": "enabled", "budget_tokens": 100}}, "unsupported_parameter"),
        ({"mcp_servers": []}, "unsupported_parameter"),
        ({"tools": [{"type": "web_search_20250305", "name": "web_search"}]}, "unsupported_feature"),
        (
            {"messages": [{"role": "user", "content": [{"type": "document", "source": {}}]}]},
            "unsupported_feature",
        ),
        ({"max_tokens": 0}, "invalid_request"),
        ({"temperature": 1.5}, "invalid_request"),
    ],
)
def test_unsupported_anthropic_features_are_explicit(data, code) -> None:  # type: ignore[no-untyped-def]
    base = {"model": "c", "max_tokens": 10, "messages": [{"role": "user", "content": "x"}], **data}
    with pytest.raises(ProtocolError) as ei:
        parse_messages_request(base)
    assert ei.value.code == code


def test_image_in_tool_result_rejected() -> None:
    req = amsg(
        messages=[
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "t1", "name": "get_weather", "input": {}}],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": [{"type": "image", "source": {"type": "url", "url": "https://x/y.png"}}],
                    }
                ],
            },
        ],
        tools=TOOLS,
    )
    with pytest.raises(ProtocolError) as ei:
        anthropic_to_internal(req)
    assert ei.value.code == "unsupported_feature"


def test_tool_choice_mappings() -> None:
    assert anthropic_to_internal(amsg(tools=TOOLS, tool_choice={"type": "auto"}))[0].tool_choice == "auto"
    assert anthropic_to_internal(amsg(tools=TOOLS, tool_choice={"type": "none"}))[0].tool_choice == "none"
    named = anthropic_to_internal(amsg(tools=TOOLS, tool_choice={"type": "tool", "name": "get_weather"}))[0]
    assert named.tool_choice is not None and not isinstance(named.tool_choice, str)
    internal, rep = anthropic_to_internal(amsg(tool_choice={"type": "auto"}))
    assert internal.tool_choice is None and "dropped_tool_choice_without_tools" in rep.adjustments


def test_internal_to_anthropic_rejects_and_adjusts() -> None:
    base = {"model": "m", "messages": [{"role": "user", "content": "x"}]}
    for extra, param in [
        ({"response_format": {"type": "json_object"}}, "response_format"),
        ({"reasoning_effort": "low"}, "reasoning_effort"),
        ({"temperature": 1.5}, "temperature"),
        ({"logprobs": True}, "logprobs"),
    ]:
        with pytest.raises(ProtocolError) as ei:
            internal_to_anthropic_request(parse_chat_request({**base, **extra}), upstream_model="c")
        assert ei.value.param == param
    req = parse_chat_request(
        {
            "model": "m",
            "messages": [
                {"role": "user", "content": "a"},
                {"role": "system", "content": "late"},
                {"role": "user", "content": "b"},
            ],
        }
    )
    body, adj = internal_to_anthropic_request(req, upstream_model="c", default_max_tokens=77)
    assert "hoisted_system_messages" in adj and "defaulted_max_tokens:77" in adj
    assert body["max_tokens"] == 77 and body["system"][0]["text"] == "late"
    assert body["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}
    ]
    bad = parse_chat_request(
        {
            "model": "m",
            "messages": [
                {"role": "user", "content": "a"},
                {
                    "role": "assistant",
                    "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{oops"}}
                    ],
                },
            ],
        }
    )
    with pytest.raises(ProtocolError):
        internal_to_anthropic_request(bad, upstream_model="c")


def test_response_translation_both_ways() -> None:
    raw = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-x",
        "content": [
            {"type": "text", "text": "ok "},
            {"type": "tool_use", "id": "toolu_Z", "name": "f", "input": {"a": 1}},
        ],
        "stop_reason": "tool_use",
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 2},
    }
    internal = anthropic_response_to_internal(raw)
    ch = internal.choices[0]
    assert ch.finish_reason == "tool_calls" and ch.message.content == "ok "
    assert ch.message.tool_calls is not None and ch.message.tool_calls[0].id == "toolu_Z"
    assert (
        internal.usage is not None
        and internal.usage.prompt_tokens == 12
        and internal.usage.total_tokens == 17
    )
    back = internal_response_to_anthropic(internal)
    assert back.stop_reason == "tool_use" and back.id == "msg_1"
    dumped = back.model_dump(mode="json", exclude_none=True)
    assert dumped["content"][1] == {"type": "tool_use", "id": "toolu_Z", "name": "f", "input": {"a": 1}}
    assert dumped["usage"]["input_tokens"] == 12
    with pytest.raises(TranslationError):
        anthropic_response_to_internal(
            {"id": "x", "model": "m", "content": [{"type": "thinking", "thinking": "..."}]}
        )
    with pytest.raises(TranslationError):
        anthropic_response_to_internal({**raw, "stop_reason": "weird"})


def test_internal_response_with_invalid_tool_json_fails_translation() -> None:
    internal = anthropic_response_to_internal(
        {"id": "m", "model": "m", "content": [{"type": "text", "text": "x"}], "stop_reason": "end_turn"}
    )
    bad = internal.model_copy(deep=True)
    from keyladder.protocol.openai_chat import ResponseFunctionCall, ResponseToolCall

    bad.choices[0].message.tool_calls = [
        ResponseToolCall(id="c", function=ResponseFunctionCall(name="f", arguments="{x"))
    ]
    with pytest.raises(TranslationError):
        internal_response_to_anthropic(bad)


def _c(delta=None, finish=None, usage=None, choices=True):  # type: ignore[no-untyped-def]
    raw = {
        "id": "c",
        "model": "m",
        "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}] if choices else [],
    }
    if usage:
        raw["usage"] = usage
    return ChatCompletionChunk.model_validate(raw)


def _tc(index, id=None, name=None, args=None):  # type: ignore[no-untyped-def]
    d = {"index": index, "function": {}}
    if id:
        d["id"] = id
    if name:
        d["function"]["name"] = name
    if args is not None:
        d["function"]["arguments"] = args
    return {"tool_calls": [d]}


STREAM = [
    _c({"role": "assistant", "content": ""}),
    _c({"content": "Let me "}),
    _c({"content": "check."}),
    _c(_tc(0, "call_1", "f", "")),
    _c(_tc(0, args='{"a":')),
    _c(_tc(0, args="1}")),
    _c(_tc(1, "call_2", "g", "{}")),
    _c({"content": "Done"}),
    _c({}, finish="tool_calls"),
    _c(usage={"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13}, choices=False),
]


def test_openai_to_anthropic_stream_block_indices() -> None:
    tr = OpenAIToAnthropicStream(model="m", message_id="msg_x", input_tokens=9)
    events = [e for c in STREAM for e in tr.feed(c)] + tr.finish()
    kinds = [(e.type, getattr(e, "index", None)) for e in events]
    assert kinds == [
        ("message_start", None),
        ("content_block_start", 0),
        ("content_block_delta", 0),
        ("content_block_delta", 0),
        ("content_block_stop", 0),
        ("content_block_start", 1),
        ("content_block_delta", 1),
        ("content_block_delta", 1),
        ("content_block_stop", 1),
        ("content_block_start", 2),
        ("content_block_delta", 2),
        ("content_block_stop", 2),
        ("content_block_start", 3),
        ("content_block_delta", 3),
        ("content_block_stop", 3),
        ("message_delta", None),
        ("message_stop", None),
    ]
    start1 = events[5]
    assert isinstance(start1, ContentBlockStartEvent) and start1.content_block.model_dump()["id"] == "call_1"
    md = events[-2]
    assert (
        isinstance(md, MessageDeltaEvent)
        and md.delta.stop_reason == "tool_use"
        and md.usage.output_tokens == 4
    )

    # Round trip back to OpenAI chunks reproduces the same assembled message.
    back = AnthropicToOpenAIStream(model="m")
    acc = ChatStreamAccumulator()
    for e in events:
        sse = SSEEvent(data=e.model_dump_json(exclude_none=True), event=e.type)
        for ch in back.feed(parse_stream_event(sse)):
            acc.add(ch)
    res = acc.result()
    calls = res.choices[0].message.tool_calls or []
    assert [(c.id, c.function.name, json.loads(c.function.arguments)) for c in calls] == [
        ("call_1", "f", {"a": 1}),
        ("call_2", "g", {}),
    ]
    assert res.choices[0].message.content == "Let me check.Done"
    assert (
        res.choices[0].finish_reason == "tool_calls"
        and res.usage is not None
        and res.usage.total_tokens == 13
    )
    assert back.done


def test_interleaved_tool_fragments_live_vs_buffered() -> None:
    inter = [
        _c(_tc(0, "a", "f", "{")),
        _c(_tc(1, "b", "g", "{")),
        _c(_tc(0, args="}")),
        _c(_tc(1, args="}")),
        _c({}, "tool_calls"),
    ]
    live = OpenAIToAnthropicStream(model="m")
    with pytest.raises(TranslationError):
        for c in inter:
            live.feed(c)
    buf = OpenAIToAnthropicStream(model="m", tool_mode="buffered")
    events = [e for c in inter for e in buf.feed(c)] + buf.finish()
    starts = [e for e in events if isinstance(e, ContentBlockStartEvent)]
    deltas = [e for e in events if isinstance(e, ContentBlockDeltaEvent)]
    assert [s.index for s in starts] == [0, 1]
    assert [d.delta.model_dump()["partial_json"] for d in deltas] == ["{}", "{}"]
    assert sum(isinstance(e, ContentBlockStopEvent) for e in events) == 2


def test_stream_finish_without_chunks_is_valid() -> None:
    tr = OpenAIToAnthropicStream(model="m")
    evs = tr.finish()
    assert isinstance(evs[0], MessageStartEvent) and isinstance(evs[-1], MessageStopEvent)


def test_anthropic_stream_error_and_order() -> None:
    tr = AnthropicToOpenAIStream(model="m")
    with pytest.raises(TranslationError):
        tr.feed(parse_stream_event(SSEEvent(data='{"type":"content_block_stop","index":0}')))
    with pytest.raises(AnthropicStreamError) as ei:
        tr.feed(
            parse_stream_event(
                SSEEvent(data='{"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}')
            )
        )
    assert ei.value.error_type == "overloaded_error"
    with pytest.raises(TranslationError):
        parse_stream_event(SSEEvent(data="{bad"))


def test_sdk_echoed_null_keys_and_direct_caller_tolerated() -> None:
    req = parse_messages_request(
        {
            "model": "c",
            "max_tokens": 5,
            "tools": TOOLS,
            "messages": [
                {"role": "user", "content": "x"},
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "t1",
                            "name": "get_weather",
                            "input": {},
                            "caller": {"type": "direct"},
                            "cache_control": None,
                        }
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "t1", "content": "ok", "is_error": None}
                    ],
                },
            ],
        }
    )
    assert anthropic_to_internal(req)[0].messages[1].tool_calls is not None  # type: ignore[union-attr]
    with pytest.raises(ProtocolError) as ei:
        parse_messages_request(
            {
                "model": "c",
                "max_tokens": 5,
                "messages": [
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "t1",
                                "name": "f",
                                "input": {},
                                "caller": {"type": "code_execution_20250825", "tool_id": "x"},
                            }
                        ],
                    }
                ],
            }
        )
    assert ei.value.code == "unsupported_feature"
