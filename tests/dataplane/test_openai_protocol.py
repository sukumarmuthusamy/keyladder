from __future__ import annotations

import pytest

from keyladder.protocol.errors import ProtocolError
from keyladder.protocol.openai_chat import (
    ChatCompletionChunk,
    ChatStreamAccumulator,
    InputLimits,
    dump_chunk,
    dump_completion,
    estimate_request_input_tokens,
    parse_chat_request,
    request_to_upstream_body,
)

BASE = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}


def body(**kw):  # type: ignore[no-untyped-def]
    return {**BASE, **kw}


def err(data, **kw) -> ProtocolError:  # type: ignore[no-untyped-def]
    with pytest.raises(ProtocolError) as ei:
        parse_chat_request(data, **kw)
    return ei.value


def test_full_request_parses() -> None:
    req = parse_chat_request(
        {
            "model": "m",
            "messages": [
                {"role": "system", "content": "s"},
                {"role": "developer", "content": [{"type": "text", "text": "d"}]},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "u"},
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/png;base64,AA", "detail": "low"},
                        },
                    ],
                },
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {"id": "call_1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
                    ],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "result"},
            ],
            "tools": [
                {
                    "type": "function",
                    "function": {"name": "f", "parameters": {"type": "object"}, "strict": True},
                }
            ],
            "tool_choice": {"type": "function", "function": {"name": "f"}},
            "parallel_tool_calls": False,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "x", "schema": {"type": "object"}, "strict": True},
            },
            "stream": True,
            "stream_options": {"include_usage": True},
            "max_completion_tokens": 10,
            "temperature": 0.5,
            "top_p": 0.9,
            "stop": ["a"],
            "seed": 1,
            "n": 1,
            "presence_penalty": 0.1,
            "frequency_penalty": 0.1,
            "logprobs": True,
            "top_logprobs": 2,
            "user": "u1",
            "metadata": {"k": "v"},
            "reasoning_effort": "low",
            "keyladder": {"provider": "groq", "max_attempts": 2, "fallback": False, "free_only": True},
        }
    )
    assert req.wants_stream_usage and req.effective_max_output() == 10
    up = request_to_upstream_body(req)
    assert "keyladder" not in up
    assert up["response_format"]["json_schema"]["schema"] == {"type": "object"}
    assert up["messages"][3]["content"] is None


def test_unknown_field_rejected_and_named() -> None:
    e = err(body(foo=1))
    assert e.code == "unsupported_parameter" and e.param == "foo" and "foo" in e.message


def test_null_unknown_fields_ignored_and_passthrough_kept() -> None:
    req = parse_chat_request(body(foo=None, logit_bias={"1": 1}))
    assert req.passthrough == {"logit_bias": {"1": 1}}
    assert "logit_bias" not in request_to_upstream_body(req)


def test_passthrough_allowlist_configurable() -> None:
    assert err(body(logit_bias={"1": 1}), passthrough_fields=frozenset()).param == "logit_bias"
    req = parse_chat_request(body(service_tier="x"), passthrough_fields=frozenset({"service_tier"}))
    assert req.passthrough == {"service_tier": "x"}


def test_passthrough_cannot_be_injected_via_json_key() -> None:
    assert err(body(passthrough={"x": 1})).param == "passthrough"


@pytest.mark.parametrize("n", [0, 2, 5])
def test_n_other_than_one_rejected(n: int) -> None:
    e = err(body(n=n))
    assert e.code == "unsupported_parameter" and e.param == "n"


def test_message_level_errors() -> None:
    assert err(body(messages=[{"role": "user", "content": "x", "zzz": 1}])).param == "messages[0].zzz"
    assert err(body(messages=[{"role": "function", "content": "x"}])).code == "unsupported_feature"
    e = err(body(messages=[{"role": "user", "content": [{"type": "input_audio"}]}]))
    assert e.code == "unsupported_feature" and e.param == "messages[0].content[0]"
    assert err(body(messages=[])).code == "invalid_request"


def test_sdk_null_echo_fields_tolerated() -> None:
    req = parse_chat_request(
        body(
            messages=[
                {"role": "user", "content": "x"},
                {
                    "role": "assistant",
                    "content": "y",
                    "refusal": None,
                    "audio": None,
                    "function_call": None,
                    "annotations": [],
                },
            ]
        )
    )
    assert len(req.messages) == 2


def test_semantic_checks() -> None:
    assert err(body(tool_choice="required")).param == "tool_choice"
    tools = [{"type": "function", "function": {"name": "a"}}]
    assert (
        err(body(tools=tools, tool_choice={"type": "function", "function": {"name": "b"}})).code
        == "invalid_request"
    )
    assert err(body(tools=tools + tools)).param == "tools"
    assert err(body(stream_options={"include_usage": True})).param == "stream_options"
    assert (
        err(body(messages=[{"role": "tool", "tool_call_id": "c", "content": "x"}])).param
        == "messages[0].tool_call_id"
    )
    assert (
        err(body(response_format={"type": "json_schema", "json_schema": {"name": "x"}})).param
        == "response_format"
    )
    assert err(body(temperature=3)).param == "temperature"
    assert err(body(response_format={"type": "xml"})).code == "unsupported_feature"


def test_input_limits() -> None:
    lim = InputLimits(
        max_messages=2, max_total_chars=10, max_tools=1, max_schema_depth=3, max_schema_bytes=150
    )
    assert err(body(messages=[{"role": "user", "content": "a"}] * 3), limits=lim).code == "request_too_large"
    assert err(body(messages=[{"role": "user", "content": "x" * 11}]), limits=lim).code == "request_too_large"
    tools = [{"type": "function", "function": {"name": n}} for n in "ab"]
    assert err(body(tools=tools), limits=lim).param == "tools"
    deep = {
        "type": "object",
        "properties": {"a": {"type": "object", "properties": {"b": {"type": "string"}}}},
    }
    e = err(body(tools=[{"type": "function", "function": {"name": "a", "parameters": deep}}]), limits=lim)
    assert e.code == "request_too_large" and "depth" in e.message
    big = {"type": "object", "description": "y" * 200}
    e = err(body(tools=[{"type": "function", "function": {"name": "a", "parameters": big}}]), limits=lim)
    assert "bytes" in e.message
    assert err(body(stop=["a", "b", "c", "d", "e"])).param == "stop"


def test_token_estimate_counts_tools_and_images() -> None:
    plain = estimate_request_input_tokens(parse_chat_request(body()))
    with_tool = estimate_request_input_tokens(
        parse_chat_request(
            body(tools=[{"type": "function", "function": {"name": "a", "description": "x" * 300}}])
        )
    )
    with_image = estimate_request_input_tokens(
        parse_chat_request(
            body(
                messages=[
                    {
                        "role": "user",
                        "content": [{"type": "image_url", "image_url": {"url": "https://img.example/u.png"}}],
                    }
                ]
            )
        )
    )
    assert with_tool >= plain + 100
    assert with_image >= 2000


def test_accumulator_assembles_tool_calls() -> None:
    acc = ChatStreamAccumulator()
    raws = [
        {
            "id": "c",
            "model": "m",
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Hi "}}],
        },
        {
            "id": "c",
            "model": "m",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_a",
                                "type": "function",
                                "function": {"name": "f", "arguments": ""},
                            }
                        ]
                    },
                }
            ],
        },
        {
            "id": "c",
            "model": "m",
            "choices": [
                {"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '{"x":'}}]}}
            ],
        },
        {
            "id": "c",
            "model": "m",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {"index": 1, "id": "call_b", "function": {"name": "g", "arguments": "{}"}}
                        ]
                    },
                }
            ],
        },
        {
            "id": "c",
            "model": "m",
            "choices": [
                {"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "1}"}}]}}
            ],
        },
        {"id": "c", "model": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        {
            "id": "c",
            "model": "m",
            "choices": [],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
        },
    ]
    for r in raws:
        acc.add(ChatCompletionChunk.model_validate(r))
    res = acc.result()
    calls = res.choices[0].message.tool_calls
    assert calls is not None
    assert [(c.id, c.function.name, c.function.arguments) for c in calls] == [
        ("call_a", "f", '{"x":1}'),
        ("call_b", "g", "{}"),
    ]
    assert (
        res.choices[0].finish_reason == "tool_calls" and res.usage is not None and res.usage.total_tokens == 7
    )
    assert res.choices[0].message.content == "Hi "


def test_dump_helpers_keep_required_null_keys() -> None:
    c = ChatCompletionChunk.model_validate(
        {"id": "c", "model": "m", "choices": [{"index": 0, "delta": {"content": "x"}}]}
    )
    assert dump_chunk(c)["choices"][0]["finish_reason"] is None
    acc = ChatStreamAccumulator()
    acc.add(c)
    d = dump_completion(acc.result())
    assert "finish_reason" in d["choices"][0] and d["choices"][0]["message"]["content"] == "x"
