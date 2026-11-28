"""Contract: the official SDKs accept the mock upstream's wire format (no sockets: ASGITransport)."""

from __future__ import annotations

import json
from typing import Any

import anthropic
import httpx
import httpx2  # the anthropic SDK in this lockfile is built on httpx2, which rejects httpx objects
import openai
import pytest

TOOLS: list[Any] = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Weather",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    }
]
A_TOOLS: list[Any] = [
    {
        "name": "get_weather",
        "description": "Weather",
        "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
    }
]


@pytest.fixture
def oai(mock_app: Any) -> openai.AsyncOpenAI:
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=mock_app))
    return openai.AsyncOpenAI(api_key="sk-test", base_url="http://mock/v1", http_client=http, max_retries=0)


@pytest.fixture
def ant(mock_app: Any) -> anthropic.AsyncAnthropic:
    http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=mock_app))
    return anthropic.AsyncAnthropic(
        api_key="sk-ant-test", base_url="http://mock", http_client=http, max_retries=0
    )


async def test_openai_sdk_text_and_usage(oai: openai.AsyncOpenAI) -> None:
    r = await oai.chat.completions.create(model="mock-text", messages=[{"role": "user", "content": "hi"}])
    assert r.choices[0].message.content == "Mock reply to: hi" and r.choices[0].finish_reason == "stop"
    assert r.usage is not None and r.usage.total_tokens == r.usage.prompt_tokens + r.usage.completion_tokens


async def test_openai_sdk_tool_loop(oai: openai.AsyncOpenAI) -> None:
    msgs: list[Any] = [{"role": "user", "content": "weather in Paris?"}]
    r = await oai.chat.completions.create(model="mock-parallel-tools", messages=msgs, tools=TOOLS)
    calls = r.choices[0].message.tool_calls or []
    assert r.choices[0].finish_reason == "tool_calls" and len(calls) == 2
    assert json.loads(calls[0].function.arguments) == {"city": "example"}  # type: ignore[union-attr]
    msgs.append(r.choices[0].message.model_dump(exclude_none=True))
    for c in calls:
        msgs.append({"role": "tool", "tool_call_id": c.id, "content": "sunny"})
    r2 = await oai.chat.completions.create(model="mock-parallel-tools", messages=msgs, tools=TOOLS)
    assert r2.choices[0].message.content == "Tool result received: sunny"


@pytest.mark.parametrize("model", ["mock-tools", "mock-fragmented"])
async def test_openai_sdk_streaming_tool_calls_and_usage(oai: openai.AsyncOpenAI, model: str) -> None:
    stream = await oai.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": "x"}],
        tools=TOOLS,
        stream=True,
        stream_options={"include_usage": True},
    )
    args, name, ids, finish, usage = "", None, set(), None, None
    async for ev in stream:
        if ev.usage is not None:
            usage = ev.usage
        for ch in ev.choices:
            for tc in ch.delta.tool_calls or []:
                if tc.id:
                    ids.add(tc.id)
                if tc.function and tc.function.name:
                    name = tc.function.name
                if tc.function and tc.function.arguments:
                    args += tc.function.arguments
            finish = ch.finish_reason or finish
    assert name == "get_weather" and json.loads(args) == {"city": "example"} and len(ids) == 1
    assert finish == "tool_calls" and usage is not None and usage.completion_tokens > 0


async def test_openai_sdk_error_types(oai: openai.AsyncOpenAI) -> None:
    with pytest.raises(openai.RateLimitError) as ei:
        await oai.chat.completions.create(model="mock-429", messages=[{"role": "user", "content": "x"}])
    assert ei.value.response.headers["retry-after"] == "7"
    with pytest.raises(openai.AuthenticationError):
        await oai.chat.completions.create(model="mock-401", messages=[{"role": "user", "content": "x"}])
    with pytest.raises(openai.NotFoundError):
        await oai.chat.completions.create(model="nope", messages=[{"role": "user", "content": "x"}])
    models = await oai.models.list()
    assert "mock-text" in [m.id for m in models.data]
    emb = await oai.embeddings.create(model="mock-embed", input="hello")
    assert len(emb.data[0].embedding) == 8


async def test_anthropic_sdk_text_and_tools(ant: anthropic.AsyncAnthropic) -> None:
    m = await ant.messages.create(
        model="mock-text", max_tokens=100, messages=[{"role": "user", "content": "hi"}]
    )
    assert (
        m.content[0].type == "text"
        and m.content[0].text == "Mock reply to: hi"
        and m.stop_reason == "end_turn"
    )
    assert m.id.startswith("msg_") and m.usage.input_tokens > 0
    t = await ant.messages.create(
        model="mock-parallel-tools",
        max_tokens=100,
        tools=A_TOOLS,
        messages=[{"role": "user", "content": "weather?"}],
    )
    uses = [b for b in t.content if b.type == "tool_use"]
    assert t.stop_reason == "tool_use" and len(uses) == 2 and uses[0].input == {"city": "example"}
    assert all(u.id.startswith("toolu_01") for u in uses)
    follow = await ant.messages.create(
        model="mock-parallel-tools",
        max_tokens=100,
        tools=A_TOOLS,
        messages=[
            {"role": "user", "content": "weather?"},
            {"role": "assistant", "content": [u.model_dump() for u in uses]},
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": u.id, "content": "rain"} for u in uses],
            },
        ],
    )
    assert follow.content[0].type == "text" and "rain" in follow.content[0].text


@pytest.mark.parametrize("model", ["mock-parallel-tools", "mock-fragmented", "mock-text"])
async def test_anthropic_sdk_streaming(ant: anthropic.AsyncAnthropic, model: str) -> None:
    async with ant.messages.stream(
        model=model, max_tokens=200, tools=A_TOOLS, messages=[{"role": "user", "content": "hello"}]
    ) as s:
        async for _ in s:
            pass
        final = await s.get_final_message()
    if model == "mock-text":
        assert final.content[0].type == "text" and final.stop_reason == "end_turn"
    else:
        uses = [b for b in final.content if b.type == "tool_use"]
        assert uses and all(u.input == {"city": "example"} for u in uses) and final.stop_reason == "tool_use"
    assert final.usage.output_tokens > 0


async def test_anthropic_sdk_errors(ant: anthropic.AsyncAnthropic) -> None:
    with pytest.raises(anthropic.RateLimitError):
        await ant.messages.create(
            model="mock-429", max_tokens=10, messages=[{"role": "user", "content": "x"}]
        )
    with pytest.raises(anthropic.InternalServerError):
        await ant.messages.create(
            model="mock-500", max_tokens=10, messages=[{"role": "user", "content": "x"}]
        )
    with pytest.raises(anthropic.BadRequestError):
        await ant.messages.create(
            model="mock-text",
            max_tokens=10,
            messages=[{"role": "user", "content": "x"}],
            extra_body={"thinking": {"type": "enabled", "budget_tokens": 1024}},
        )
