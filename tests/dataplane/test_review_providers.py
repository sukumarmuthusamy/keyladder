"""Regression tests for review findings in providers (adapters, HTTP plumbing, classification)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from keyladder.catalog.registry import get_profile
from keyladder.protocol.anthropic_messages import OpenAIToAnthropicStream
from keyladder.protocol.errors import TranslationError
from keyladder.protocol.openai_chat import ChatCompletionChunk, ChatStreamAccumulator
from keyladder.providers.anthropic import AnthropicAdapter
from keyladder.providers.base import (
    ErrorClass,
    UpstreamError,
    parse_duration,
    parse_rate_limit_headers,
    scrub,
)
from keyladder.providers.openai_compat import OpenAICompatAdapter

from .helpers import NOW, RecordingStream, areq, chat_req, chunk, profile, sse_body, transport


def stream_resp(
    parts: list[bytes],
    rec: list[RecordingStream] | None = None,
    status: int = 200,
    headers: dict[str, str] | None = None,
):  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response:
        s = RecordingStream(parts)
        if rec is not None:
            rec.append(s)
        return httpx.Response(
            status, stream=s, headers={"content-type": "text/event-stream", **(headers or {})}
        )

    return handler


async def drain(ad: Any, req: Any) -> tuple[list[ChatCompletionChunk], Any]:
    out: list[ChatCompletionChunk] = []
    async with ad.chat_stream(req) as s:
        async for c in s:
            out.append(c)
    return out, s


# ---------------------------------------------------------------- H5: OpenRouter mid-stream errors

OR_MID = {
    "id": "gen-1",
    "object": "chat.completion.chunk",
    "created": 1,
    "model": "x",
    "provider": "P",
    "error": {"code": "server_error", "message": "Provider disconnected unexpectedly"},
    "choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": "error"}],
}


async def test_h5_openrouter_midstream_error_is_interrupted_not_success() -> None:
    got: list[ChatCompletionChunk] = []
    async with transport(
        stream_resp([sse_body(chunk("The answer is"), done=False), sse_body(OR_MID)])
    ) as client:
        with pytest.raises(UpstreamError) as ei:
            async with OpenAICompatAdapter(profile(), client).chat_stream(areq(chat_req(stream=True))) as s:
                async for c in s:
                    got.append(c)
    assert ei.value.error_class is ErrorClass.STREAM_INTERRUPTED and s.summary is None
    assert [c.choices[0].delta.content for c in got] == ["The answer is"]


async def test_h5_error_before_output_keeps_its_class_and_falls_back() -> None:
    async with transport(stream_resp([sse_body(OR_MID)])) as client:
        with pytest.raises(UpstreamError) as ei:
            await drain(OpenAICompatAdapter(profile(), client), areq(chat_req(stream=True)))
    assert ei.value.error_class is ErrorClass.UPSTREAM_UNAVAILABLE
    assert ei.value.decision(committed_stream=False, retry_uncertain=False).fallback


@pytest.mark.parametrize("finish", ["error"])
async def test_h5_finish_reason_error_and_non_stream_error_with_choices(finish: str) -> None:
    async with transport(
        stream_resp([sse_body(chunk("x"), done=False), sse_body(chunk(finish=finish))])
    ) as client:
        with pytest.raises(UpstreamError) as ei:
            await drain(OpenAICompatAdapter(profile(), client), areq(chat_req(stream=True)))
    assert ei.value.error_class is ErrorClass.STREAM_INTERRUPTED  # output was yielded first
    async with transport(stream_resp([sse_body(chunk("x"), chunk(finish=finish))])) as client:
        with pytest.raises(UpstreamError) as ei:
            await drain(OpenAICompatAdapter(profile(), client), areq(chat_req(stream=True)))
    assert ei.value.error_class is ErrorClass.UPSTREAM_UNAVAILABLE  # same read: nothing reached the client
    body = {
        "id": "x",
        "model": "m",
        "error": {"message": "upstream failed", "code": 502},
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "partial"}, "finish_reason": "error"}
        ],
    }
    async with transport(lambda r: httpx.Response(200, json=body)) as client:
        with pytest.raises(UpstreamError):
            await OpenAICompatAdapter(profile(), client).chat(areq())


async def test_h5_unknown_finish_reason_is_not_reported_as_stop() -> None:
    async with transport(stream_resp([sse_body(chunk("x"), chunk(finish="weird_reason"))])) as client:
        _chunks, s = await drain(OpenAICompatAdapter(profile(), client), areq(chat_req(stream=True)))
    assert s.summary.finish_reason is None and "finish_reason_unknown:weird_reason" in s.summary.adjustments


# ---------------------------------------------------------------- H8: content-free chunks do not commit

ANTHROPIC_START = (
    b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1","type":"message",'
    b'"role":"assistant","model":"c","content":[],"usage":{"input_tokens":3,"output_tokens":0}}}\n\n'
)
ANTHROPIC_OVERLOAD = (
    b'event: error\ndata: {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}\n\n'
)


async def test_h8_anthropic_overload_after_message_start_still_falls_back() -> None:
    parts = [ANTHROPIC_START, b'event: ping\ndata: {"type":"ping"}\n\n', ANTHROPIC_OVERLOAD]
    got: list[ChatCompletionChunk] = []
    async with transport(stream_resp(parts)) as client:
        ad = AnthropicAdapter(get_profile("anthropic"), client)
        with pytest.raises(UpstreamError) as ei:
            async with ad.chat_stream(areq(chat_req(stream=True))) as s:
                async for c in s:
                    got.append(c)
    assert got == [] and not s.has_output
    assert ei.value.error_class is ErrorClass.UPSTREAM_UNAVAILABLE
    assert ei.value.decision(committed_stream=s.has_output, retry_uncertain=False).fallback is True


async def test_h8_role_merged_into_first_content_chunk() -> None:
    role = chunk("")
    role["choices"][0]["delta"]["role"] = "assistant"
    async with transport(
        stream_resp([sse_body(role, done=False), sse_body(chunk("hi"), chunk(finish="stop"))])
    ) as client:
        chunks, s = await drain(OpenAICompatAdapter(profile(), client), areq(chat_req(stream=True)))
    assert chunks[0].choices[0].delta.role == "assistant" and chunks[0].choices[0].delta.content == "hi"
    assert s.has_output and len(chunks) == 2
    # an empty-but-successful stream still yields its role chunk at completion
    async with transport(stream_resp([sse_body(role)])) as client:
        chunks, s = await drain(OpenAICompatAdapter(profile(), client), areq(chat_req(stream=True)))
    assert len(chunks) == 1 and s.summary is not None


# ---------------------------------------------------------------- M3: empty / keepalive-only stream


@pytest.mark.parametrize("body", [b"", b": keepalive\n\n: keepalive\n\n"])
async def test_m3_eof_before_output_falls_back(body: bytes) -> None:
    async with transport(stream_resp([body])) as client:
        with pytest.raises(UpstreamError) as ei:
            await drain(OpenAICompatAdapter(profile(), client), areq(chat_req(stream=True)))
    assert ei.value.error_class is not ErrorClass.STREAM_INTERRUPTED
    assert ei.value.decision(committed_stream=False, retry_uncertain=False).fallback


# ---------------------------------------------------------------- M1: hostile input never escapes


async def _hostile(
    status: int, headers: dict[str, str], body: bytes, stream: bool
) -> tuple[BaseException | None, bool]:
    rec: list[RecordingStream] = []
    ctype = "text/event-stream" if stream else "application/json"

    def handler(request: httpx.Request) -> httpx.Response:
        s = RecordingStream([body])
        rec.append(s)
        return httpx.Response(status, stream=s, headers={"content-type": ctype, **headers})

    async with transport(handler) as client:
        ad = OpenAICompatAdapter(profile(), client)
        try:
            if stream:
                await drain(ad, areq(chat_req(stream=True)))
            else:
                await ad.chat(areq())
        except BaseException as exc:
            return exc, rec[0].closed
    return None, rec[0].closed


@pytest.mark.parametrize(
    ("headers", "body", "stream"),
    [
        (
            {"x-ratelimit-limit-requests": "inf"},
            json.dumps({"id": "x", "model": "m", "choices": [{"message": {"content": "a"}}]}).encode(),
            False,
        ),
        ({"x-ratelimit-limit-requests": "1e400", "retry-after-ms": "nan"}, b"data: [DONE]\n\n", True),
        ({}, b"[" * 200_000 + b"]" * 200_000, False),
        ({}, b"data: " + b"[" * 100_000 + b"]" * 100_000 + b"\n\n", True),
        ({}, b"retry: \xc2\xb2\n" + sse_body(chunk("hi", finish="stop")), True),
    ],
)
async def test_m1_hostile_inputs_only_raise_upstream_error_and_close(headers, body, stream) -> None:  # type: ignore[no-untyped-def]
    exc, closed = await _hostile(200, headers, body, stream)
    assert exc is None or isinstance(exc, UpstreamError), repr(exc)
    assert closed


@settings(max_examples=120, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    status=st.sampled_from([200, 200, 400, 429, 500, 503]),
    hk=st.sampled_from(
        ["x-ratelimit-limit-requests", "retry-after", "retry-after-ms", "x-ratelimit-reset-requests"]
    ),
    hv=st.text(alphabet="0123456789.-eEinfa ", max_size=12),
    body=st.binary(max_size=400),
    stream=st.booleans(),
)
def test_m1_fuzz_only_upstream_error(status, hk, hv, body, stream) -> None:  # type: ignore[no-untyped-def]
    exc, closed = asyncio.run(_hostile(status, {hk: hv} if hv.strip() else {}, body, stream))
    assert exc is None or isinstance(exc, UpstreamError), repr(exc)
    assert closed


# ---------------------------------------------------------------- M4: tool calls without index


P12 = [
    {
        "id": "c",
        "model": "m",
        "choices": [
            {
                "index": 0,
                "delta": {
                    "tool_calls": [
                        {
                            "id": "call_a",
                            "type": "function",
                            "function": {"name": "get_weather", "arguments": '{"city":"Paris"}'},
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
            {
                "index": 0,
                "delta": {
                    "tool_calls": [
                        {
                            "id": "call_b",
                            "type": "function",
                            "function": {"name": "get_time", "arguments": '{"tz":"UTC"}'},
                        }
                    ]
                },
            }
        ],
    },
    {"id": "c", "model": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
]
P12_INDEX0 = [
    json.loads(json.dumps(c).replace('"tool_calls": [{"id"', '"tool_calls": [{"index": 0, "id"')) for c in P12
]
EXPECTED = [("call_a", "get_weather", {"city": "Paris"}), ("call_b", "get_time", {"tz": "UTC"})]


@pytest.mark.parametrize("raws", [P12, P12_INDEX0])
async def test_m4_adapter_splits_calls_without_index(raws: list[dict[str, Any]]) -> None:
    async with transport(stream_resp([sse_body(*raws)])) as client:
        chunks, _ = await drain(OpenAICompatAdapter(profile(), client), areq(chat_req(stream=True)))
    acc = ChatStreamAccumulator()
    for c in chunks:
        acc.add(c)
    calls = acc.result().choices[0].message.tool_calls or []
    assert [(c.id, c.function.name, json.loads(c.function.arguments)) for c in calls] == EXPECTED


@pytest.mark.parametrize("mode", ["live", "buffered"])
def test_m4_translator_and_accumulator_split_reused_index(mode: str) -> None:
    chunks = [ChatCompletionChunk.model_validate(r) for r in P12_INDEX0]
    acc = ChatStreamAccumulator()
    for c in chunks:
        acc.add(c)
    assert [c.id for c in acc.result().choices[0].message.tool_calls or []] == ["call_a", "call_b"]
    tr = OpenAIToAnthropicStream(model="m", tool_mode=mode)  # type: ignore[arg-type]
    events = [e for c in chunks for e in tr.feed(c)] + tr.finish()
    starts = [e for e in events if e.type == "content_block_start"]
    assert [s.content_block.model_dump()["id"] for s in starts] == ["call_a", "call_b"]  # type: ignore[union-attr]
    deltas = {
        e.index: e.delta.model_dump()["partial_json"] for e in events if e.type == "content_block_delta"
    }  # type: ignore[union-attr]
    assert [json.loads(v) for v in deltas.values()] == [{"city": "Paris"}, {"tz": "UTC"}]


# ---------------------------------------------------------------- M5: invalid tool JSON in streams


@pytest.mark.parametrize("mode", ["live", "buffered"])
@pytest.mark.parametrize("args", ["not json", "[1,2]"])
def test_m5_stream_translation_refuses_invalid_tool_json(mode: str, args: str) -> None:
    raws = [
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
                                "id": "call_x",
                                "type": "function",
                                "function": {"name": "f", "arguments": args},
                            }
                        ]
                    },
                }
            ],
        },
        {"id": "c", "model": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    ]
    tr = OpenAIToAnthropicStream(model="m", tool_mode=mode)  # type: ignore[arg-type]
    with pytest.raises(TranslationError):
        for r in raws:
            tr.feed(ChatCompletionChunk.model_validate(r))
        tr.finish()


# ---------------------------------------------------------------- L3 / L6


def test_l3_nan_and_epoch_reset_values() -> None:
    assert parse_duration("nan") is None and parse_duration("inf") is None
    epoch_ms = str(int((NOW.timestamp() + 60) * 1000))
    assert parse_duration(epoch_ms, now=NOW) == pytest.approx(60, abs=1)
    assert parse_duration(str(int(NOW.timestamp() + 30)), now=NOW) == pytest.approx(30, abs=1)
    info = parse_rate_limit_headers(
        httpx.Headers({"retry-after-ms": "nan", "x-ratelimit-limit": "20", "x-ratelimit-reset": epoch_ms}),
        now=NOW,
    )
    assert (
        info is not None and info.retry_after_s is None and info.reset_requests_s == pytest.approx(60, abs=1)
    )


def test_l6_scrub_strips_newlines_c1_and_bidi() -> None:
    out = scrub("line1\nline2\x85‮evil⁦x")
    assert "\n" not in out and "\x85" not in out and "‮" not in out and "⁦" not in out


# ---------------------------------------------------------------- H4 / M2 / L8 / L9: classification

from datetime import UTC, datetime  # noqa: E402
from pathlib import Path  # noqa: E402

from keyladder.providers.anthropic import classify_anthropic_error  # noqa: E402
from keyladder.providers.base import ErrorRule  # noqa: E402
from keyladder.providers.openai_compat import classify_openai_error  # noqa: E402

FX = Path(__file__).parent / "fixtures" / "provider_errors"

# fixture -> (class, fallback, quarantine, disable)
FIXTURE_EXPECTATIONS = {
    "openrouter_403_moderation.json": (ErrorClass.CONTENT_FILTERED, False, False, False),
    "openrouter_404_no_endpoints_tools.json": (ErrorClass.INVALID_REQUEST, False, False, False),
    "openai_400_invalid_function_parameters.json": (ErrorClass.INVALID_REQUEST, False, False, False),
    "openai_400_echoed_user_text.json": (ErrorClass.INVALID_REQUEST, False, False, False),
    "openai_429_tpm.json": (ErrorClass.RATE_LIMITED, True, False, False),
    "openai_404_model.json": (ErrorClass.MODEL_NOT_FOUND, True, False, True),
    "gemini_400_api_key_invalid.json": (ErrorClass.AUTH_FAILED, True, True, False),
    "gemini_400_context_overflow.json": (ErrorClass.CONTEXT_TOO_LONG, False, False, False),
    "gemini_429_free_tier_per_day.json": (ErrorClass.QUOTA_EXHAUSTED, True, False, False),
    "gemini_429_free_tier_per_minute.json": (ErrorClass.RATE_LIMITED, True, False, False),
}


@pytest.mark.parametrize("name", sorted(FIXTURE_EXPECTATIONS))
async def test_h4_m2_fixture_body_to_decision_end_to_end(name: str) -> None:
    fx = json.loads((FX / name).read_text())
    raw = json.dumps(fx["body"]).encode()
    async with transport(lambda r: httpx.Response(fx["status"], content=raw)) as client:
        with pytest.raises(UpstreamError) as ei:
            await OpenAICompatAdapter(get_profile("gemini"), client).chat(areq(upstream_model="gpt-99"))
    d = ei.value.decision(committed_stream=False, retry_uncertain=False)
    assert (ei.value.error_class, d.fallback, d.quarantine, d.disable_deployment) == FIXTURE_EXPECTATIONS[
        name
    ]


def test_m2_gemini_daily_quota_cools_down_until_pacific_midnight() -> None:
    body = json.dumps(json.loads((FX / "gemini_429_free_tier_per_day.json").read_text())["body"]).encode()
    now = datetime(2026, 11, 26, 20, 0, tzinfo=UTC)  # 12:00 in Los Angeles (PST, UTC-8)
    e = classify_openai_error(429, body, httpx.Headers(), quota_reset_tz="America/Los_Angeles", now=now)
    assert e.error_class is ErrorClass.QUOTA_EXHAUSTED and e.retry_after_s == pytest.approx(12 * 3600)
    no_tz = classify_openai_error(429, body, httpx.Headers())
    assert no_tz.error_class is ErrorClass.QUOTA_EXHAUSTED  # never the 41 s "retry in" hint as rate limit


@settings(max_examples=300, deadline=None)
@given(text=st.text(max_size=200))
def test_h4_property_client_text_in_400_never_escalates(text: str) -> None:
    for body in (
        json.dumps(
            {"error": {"message": f"Invalid value: '{text}'", "type": "invalid_request_error"}}
        ).encode(),
        text.encode(),
    ):
        cls = classify_openai_error(400, body, httpx.Headers()).error_class
        assert cls in {ErrorClass.INVALID_REQUEST, ErrorClass.CONTEXT_TOO_LONG, ErrorClass.CONTENT_FILTERED}
        a = classify_anthropic_error(
            400,
            json.dumps(
                {"type": "error", "error": {"type": "invalid_request_error", "message": f"bad: {text}"}}
            ).encode(),
            {},
        )
        assert a.error_class in {ErrorClass.INVALID_REQUEST, ErrorClass.CONTEXT_TOO_LONG}


def test_h4_profile_error_rules_take_precedence() -> None:
    rules = (
        ErrorRule(contains="weird vendor overload", error_class=ErrorClass.UPSTREAM_UNAVAILABLE, status=400),
    )
    body = b'{"error":{"message":"Weird vendor overload, try later"}}'
    assert (
        classify_openai_error(400, body, httpx.Headers(), rules=rules).error_class
        is ErrorClass.UPSTREAM_UNAVAILABLE
    )
    assert classify_openai_error(400, body, httpx.Headers()).error_class is ErrorClass.INVALID_REQUEST


def test_h4_generic_404_is_not_a_permanent_disable() -> None:
    e = classify_openai_error(404, b"<html>Not Found</html>", httpx.Headers())
    assert e.error_class is ErrorClass.UPSTREAM_UNAVAILABLE
    named = classify_openai_error(
        404, b'{"error":{"message":"gpt-99 is gone"}}', httpx.Headers(), upstream_model="gpt-99"
    )
    assert named.error_class is ErrorClass.MODEL_NOT_FOUND


def test_l8_anthropic_5xx_with_invalid_request_type_is_unavailable() -> None:
    body = json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": "x"}}).encode()
    assert classify_anthropic_error(500, body, {}).error_class is ErrorClass.UPSTREAM_UNAVAILABLE


async def test_m1_aenter_failure_after_send_closes_response(monkeypatch: pytest.MonkeyPatch) -> None:
    from keyladder.providers import http as kl_http

    def boom(*a: Any, **k: Any) -> Any:
        raise OverflowError("hostile header")

    monkeypatch.setattr(kl_http, "parse_rate_limit_headers", boom)
    rec: list[RecordingStream] = []
    async with transport(stream_resp([sse_body(chunk("x"))], rec=rec)) as client:
        with pytest.raises(UpstreamError) as ei:
            async with OpenAICompatAdapter(profile(), client).chat_stream(areq(chat_req(stream=True))):
                pass
    assert ei.value.error_class is ErrorClass.MALFORMED_RESPONSE and rec[0].closed
