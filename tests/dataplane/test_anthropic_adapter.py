from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from keyladder.catalog.registry import get_profile
from keyladder.protocol.openai_chat import ChatStreamAccumulator
from keyladder.providers.anthropic import AnthropicAdapter, classify_anthropic_error
from keyladder.providers.base import ErrorClass, UpstreamError, UsageConfidence

from .helpers import areq, chat_req

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    }
]


def adapter(client: httpx.AsyncClient) -> AnthropicAdapter:
    return AnthropicAdapter(get_profile("anthropic"), client)


def mreq(model: str, **kw: Any):  # type: ignore[no-untyped-def]
    # the mock listens on a local address: the endpoint must be marked local for the egress guard
    return areq(
        chat_req(model=model, **kw), upstream_model=model, base_url="http://mock/v1", allow_local=True
    )


async def test_chat_text_and_headers(mock_client: httpx.AsyncClient, mock_app: Any) -> None:
    res = await adapter(mock_client).chat(
        mreq("mock-text", messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "ping"}])
    )
    assert res.response.choices[0].message.content == "Mock reply to: ping"
    assert res.response.choices[0].finish_reason == "stop"
    assert res.usage.confidence is UsageConfidence.OBSERVED and res.usage.input_tokens > 0
    assert "defaulted_max_tokens:4096" in res.adjustments
    rec = mock_app.state.mock_state.requests[-1]
    assert rec["path"] == "/v1/messages" and rec["headers"]["anthropic-version"] == "2023-06-01"
    assert "x-api-key" not in rec["headers"] and rec["body"]["system"] == [{"type": "text", "text": "s"}]


async def test_chat_tools_and_tool_result_round_trip(mock_client: httpx.AsyncClient) -> None:
    ad = adapter(mock_client)
    first = await ad.chat(mreq("mock-tools", tools=TOOLS, tool_choice="required"))
    calls = first.response.choices[0].message.tool_calls or []
    assert first.response.choices[0].finish_reason == "tool_calls"
    assert calls[0].id.startswith("toolu_01") and json.loads(calls[0].function.arguments) == {
        "city": "example"
    }
    follow = await ad.chat(
        mreq(
            "mock-tools",
            tools=TOOLS,
            messages=[
                {"role": "user", "content": "weather?"},
                {"role": "assistant", "tool_calls": [c.model_dump() for c in calls]},
                {"role": "tool", "tool_call_id": calls[0].id, "content": "sunny"},
            ],
        )
    )
    assert follow.response.choices[0].message.content == "Tool result received: sunny"


@pytest.mark.parametrize("model", ["mock-parallel-tools", "mock-fragmented"])
async def test_stream_tools(mock_client: httpx.AsyncClient, model: str) -> None:
    acc = ChatStreamAccumulator()
    async with adapter(mock_client).chat_stream(
        mreq(model, tools=TOOLS, stream=True, stream_options={"include_usage": True})
    ) as s:
        async for c in s:
            acc.add(c)
    res = acc.result()
    n = 2 if model == "mock-parallel-tools" else 1
    assert len(res.choices[0].message.tool_calls or []) == n
    assert res.choices[0].finish_reason == "tool_calls" and res.usage is not None
    assert s.summary is not None and s.summary.usage.confidence is UsageConfidence.OBSERVED


async def test_stream_cut_before_and_after_output() -> None:
    from keyladder.mock_upstream.server import MockConfig, create_app

    for cut, expected, fallback in (
        (2, ErrorClass.UPSTREAM_UNAVAILABLE, True),
        (5, ErrorClass.STREAM_INTERRUPTED, False),
    ):
        app = create_app(MockConfig(stream_cut_after=cut))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://mock"
        ) as client:
            with pytest.raises(UpstreamError) as ei:
                async with adapter(client).chat_stream(mreq("mock-stream-cut", stream=True)) as s:
                    async for _ in s:
                        pass
        assert ei.value.error_class is expected, cut
        assert ei.value.decision(committed_stream=s.has_output, retry_uncertain=False).fallback is fallback


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("mock-429", ErrorClass.RATE_LIMITED),
        ("mock-quota", ErrorClass.QUOTA_EXHAUSTED),
        ("mock-500", ErrorClass.UPSTREAM_UNAVAILABLE),
        ("mock-401", ErrorClass.AUTH_FAILED),
        ("mock-context", ErrorClass.CONTEXT_TOO_LONG),
        ("no-such-model", ErrorClass.MODEL_NOT_FOUND),
        ("mock-malformed", ErrorClass.MALFORMED_RESPONSE),
    ],
)
async def test_error_mapping_via_mock(
    mock_client: httpx.AsyncClient, model: str, expected: ErrorClass
) -> None:
    with pytest.raises(UpstreamError) as ei:
        await adapter(mock_client).chat(mreq(model))
    assert ei.value.error_class is expected
    if model == "mock-429":
        assert ei.value.retry_after_s == 7


@pytest.mark.parametrize(
    ("etype", "status", "msg", "expected"),
    [
        ("overloaded_error", 529, "Overloaded", ErrorClass.UPSTREAM_UNAVAILABLE),
        ("api_error", 500, "x", ErrorClass.UPSTREAM_UNAVAILABLE),
        ("rate_limit_error", 429, "x", ErrorClass.RATE_LIMITED),
        ("authentication_error", 401, "x", ErrorClass.AUTH_FAILED),
        ("permission_error", 403, "x", ErrorClass.PERMISSION_DENIED),
        ("not_found_error", 404, "x", ErrorClass.MODEL_NOT_FOUND),
        ("request_too_large", 413, "x", ErrorClass.CONTEXT_TOO_LONG),
        ("billing_error", 402, "x", ErrorClass.QUOTA_EXHAUSTED),
        ("invalid_request_error", 400, "bad", ErrorClass.INVALID_REQUEST),
        ("invalid_request_error", 400, "prompt is too long: 300000 tokens", ErrorClass.CONTEXT_TOO_LONG),
        ("invalid_request_error", 400, "Your credit balance is too low", ErrorClass.QUOTA_EXHAUSTED),
    ],
)
def test_anthropic_error_types(etype: str, status: int, msg: str, expected: ErrorClass) -> None:
    body = json.dumps({"type": "error", "error": {"type": etype, "message": msg}}).encode()
    assert classify_anthropic_error(status, body, httpx.Headers()).error_class is expected
    assert classify_anthropic_error(None, b"", {}, error_type=etype, message=msg).error_class is expected


async def test_mid_stream_overloaded_error_event() -> None:
    raw = (
        b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1","type":"message","role":"assistant","model":"c","content":[],"usage":{"input_tokens":3,"output_tokens":0}}}\n\n'  # noqa: E501
        b'event: error\ndata: {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}\n\n'
    )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, content=raw, headers={"content-type": "text/event-stream"})
        )
    ) as client:
        got = []
        with pytest.raises(UpstreamError) as ei:
            async with adapter(client).chat_stream(areq(chat_req(stream=True))) as s:
                async for c in s:
                    got.append(c)
    # the role chunk was yielded first, so the failure counts as an interrupted stream
    assert ei.value.error_class in (ErrorClass.UPSTREAM_UNAVAILABLE, ErrorClass.STREAM_INTERRUPTED)
    assert len(got) <= 1


async def test_unsupported_features_refused_before_dispatch(
    mock_client: httpx.AsyncClient, mock_app: Any
) -> None:
    before = len(mock_app.state.mock_state.requests)
    for kw in ({"response_format": {"type": "json_object"}}, {"presence_penalty": 0.5}, {"temperature": 1.7}):
        with pytest.raises(UpstreamError) as ei:
            await adapter(mock_client).chat(mreq("mock-text", **kw))
        assert ei.value.error_class is ErrorClass.INVALID_REQUEST and ei.value.request_sent is False
    assert len(mock_app.state.mock_state.requests) == before
    res = await adapter(mock_client).chat(mreq("mock-text", seed=4, metadata={"a": "b"}))
    assert {"dropped:metadata", "dropped:seed"} <= set(res.adjustments)


async def test_list_models_and_check(mock_client: httpx.AsyncClient) -> None:
    ad = adapter(mock_client)
    models = await ad.list_models(secret="k", base_url="http://mock/v1", allow_local=True)
    assert "mock-text" in [m.id for m in models]
    assert (await ad.check_credential(secret="k", base_url="http://mock/v1", allow_local=True)).ok
    refused = await ad.check_credential(secret="k", base_url="http://mock/v1")  # not marked local
    assert not refused.ok and refused.error_class is ErrorClass.CONNECT_ERROR
    bad = await ad.check_credential(secret=None, base_url="http://mock/v1", allow_local=True)
    assert not bad.ok and bad.error_class is ErrorClass.AUTH_FAILED
