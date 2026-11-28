"""Regression tests for findings of the data-plane fix verification review."""

from __future__ import annotations

import json
import traceback
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest

from keyladder.catalog.registry import get_profile
from keyladder.providers.anthropic import AnthropicAdapter
from keyladder.providers.base import AuthScheme, UpstreamError
from keyladder.providers.openai_compat import OpenAICompatAdapter

from .helpers import areq, chat_req, chunk, profile, sse_body, transport

SEC = "sk-proj-" + "Q" * 30


def _leaks(exc: BaseException) -> list[str]:
    """Frames of keyladder code whose captured locals (as an error reporter would see them) contain SEC."""
    found = []
    for fs in traceback.TracebackException.from_exception(exc, capture_locals=True).stack:
        if "/src/keyladder/" not in fs.filename:
            continue
        for name, value in (fs.locals or {}).items():
            if SEC in value:
                found.append(f"{fs.name}:{fs.lineno} local {name}")
    return found


def _adapter(
    cls: Any,
    prof: Any,
    status: int,
    body: bytes,
    exc: Exception | None = None,
    ctype: str = "application/json",
) -> Any:
    def handler(r: httpx.Request) -> httpx.Response:
        if exc is not None:
            raise exc
        return httpx.Response(status, headers={"content-type": ctype}, content=body)

    return cls(prof, transport(handler))


CUSTOM = profile(auth=AuthScheme(kind="header", header_name="x-k", prefix=""))
ANTH = get_profile("anthropic")

Call = Callable[[Any], Awaitable[Any]]


async def _chat(ad: Any) -> Any:
    return await ad.chat(areq(secret=SEC))


async def _stream(ad: Any) -> Any:
    async with ad.chat_stream(areq(chat_req(stream=True), secret=SEC)) as s:
        async for _ in s:
            pass


async def _models(ad: Any) -> Any:
    return await ad.list_models(secret=SEC, base_url="https://upstream.test/v1")


@pytest.mark.parametrize(
    ("cls", "prof", "status", "body", "exc", "call", "ctype"),
    [
        (
            OpenAICompatAdapter,
            profile(),
            401,
            b'{"error":{"message":"bad"}}',
            None,
            _chat,
            "application/json",
        ),
        (OpenAICompatAdapter, CUSTOM, 401, b"{}", None, _chat, "application/json"),
        (OpenAICompatAdapter, profile(), 0, b"", httpx.ConnectError("x"), _chat, "application/json"),
        (OpenAICompatAdapter, profile(), 0, b"", TypeError("boom"), _chat, "application/json"),
        (OpenAICompatAdapter, profile(), 500, b"{}", None, _stream, "application/json"),
        (
            OpenAICompatAdapter,
            profile(),
            200,
            sse_body(chunk("a"), {"error": {"message": "x"}}),
            None,
            _stream,
            "text/event-stream",
        ),
        (OpenAICompatAdapter, profile(), 401, b"{}", None, _models, "application/json"),
        (OpenAICompatAdapter, CUSTOM, 500, b"{}", None, _models, "application/json"),
        (AnthropicAdapter, ANTH, 401, b"{}", None, _chat, "application/json"),
        (AnthropicAdapter, ANTH, 0, b"", httpx.ReadError("x"), _chat, "application/json"),
        (AnthropicAdapter, ANTH, 401, b"{}", None, _models, "application/json"),
        (AnthropicAdapter, ANTH, 200, b"not json", None, _chat, "application/json"),
    ],
)
async def test_n2_secret_never_in_captured_frame_locals(cls, prof, status, body, exc, call, ctype) -> None:  # type: ignore[no-untyped-def]
    ad = _adapter(cls, prof, status, body, exc, ctype)
    with pytest.raises(UpstreamError) as ei:
        await call(ad)
    assert _leaks(ei.value) == []
    assert SEC not in "".join(
        traceback.TracebackException.from_exception(ei.value, capture_locals=True).format()
    )


def test_n2_secret_wrapper_is_opaque() -> None:
    from keyladder.providers.base import Secret

    s = Secret(SEC)
    assert SEC not in repr(s) and SEC not in str(s) and SEC not in f"{s}"
    assert SEC not in "{} {!r}".format(s, s)  # noqa: UP032
    assert s.reveal() == SEC and Secret.wrap(s) is s and Secret.wrap(None) is None
    with pytest.raises(TypeError):
        import pickle

        pickle.dumps(s)
    assert json.dumps({"k": str(s)}) == '{"k": "[REDACTED]"}'


# ---------------------------------------------------------------- N1: reasoning deltas are output

from keyladder.protocol.anthropic_messages import OpenAIToAnthropicStream  # noqa: E402
from keyladder.protocol.openai_chat import ChatCompletionChunk, ChatStreamAccumulator  # noqa: E402
from keyladder.providers.base import ErrorClass  # noqa: E402
from keyladder.providers.http import chunk_has_output  # noqa: E402

from .helpers import RecordingStream  # noqa: E402


def _stream_handler(parts: list[bytes]):  # type: ignore[no-untyped-def]
    def handler(r: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, stream=RecordingStream(parts), headers={"content-type": "text/event-stream"}
        )

    return handler


def _c(delta: dict[str, Any], finish: Any = None, **extra: Any) -> dict[str, Any]:
    return {
        "id": "c",
        "model": "m",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish, **extra}],
    }


async def _drain(parts: list[bytes]) -> tuple[list[ChatCompletionChunk], Any]:
    async with transport(_stream_handler(parts)) as client:
        out = []
        async with OpenAICompatAdapter(profile(), client).chat_stream(areq(chat_req(stream=True))) as s:
            async for c in s:
                out.append(c)
    return out, s


async def test_n1_reasoning_deltas_are_forwarded_in_order() -> None:
    parts = [
        sse_body(_c({"role": "assistant", "content": ""}), done=False),
        sse_body(_c({"reasoning_content": "think-1"}), done=False),
        sse_body(_c({"reasoning": "think-2"}), done=False),
        sse_body(_c({"content": "Answer"}), _c({}, "stop")),
    ]
    chunks, s = await _drain(parts)
    extras = [(c.choices[0].delta.model_extra or {}) for c in chunks]
    assert [e.get("reasoning_content") or e.get("reasoning") for e in extras[:2]] == ["think-1", "think-2"]
    assert chunks[0].choices[0].delta.role == "assistant"  # role merged into the first reasoning chunk
    assert chunks[2].choices[0].delta.content == "Answer" and s.has_output


def test_n1_chunk_has_output_rules() -> None:
    def v(raw: dict[str, Any]) -> bool:
        return chunk_has_output(ChatCompletionChunk.model_validate(raw))

    assert not v(_c({"role": "assistant", "content": ""}))
    assert not v(_c({"reasoning_content": ""}))
    assert v(_c({"reasoning_content": "x"})) and v(_c({"reasoning": "x"})) and v(_c({"audio": {"id": "a"}}))
    assert v(_c({}, logprobs={"content": [{"token": "a", "logprob": -1, "bytes": None, "top_logprobs": []}]}))


async def test_n1_integration_has_output_matches_adapter_rule() -> None:
    from keyladder.services.inference import has_output

    assert has_output(ChatCompletionChunk.model_validate(_c({"reasoning_content": "x"})))
    assert not has_output(ChatCompletionChunk.model_validate(_c({"role": "assistant", "content": ""})))


# ---------------------------------------------------------------- N4: index reuse shapes


def _tc(
    index: int, *, id: str | None = None, name: str | None = None, args: str | None = None
) -> dict[str, Any]:
    d: dict[str, Any] = {"index": index, "function": {}}
    if id:
        d["id"] = id
    if name:
        d["function"]["name"] = name
    if args is not None:
        d["function"]["arguments"] = args
    return d


@pytest.mark.parametrize(
    ("deltas", "expected"),
    [
        # (a) same function twice, no ids, both at index 0
        (
            [
                _tc(0, name="get_weather", args='{"city":"Paris"}'),
                _tc(0, name="get_weather", args='{"city":"Rome"}'),
            ],
            [("get_weather", {"city": "Paris"}), ("get_weather", {"city": "Rome"})],
        ),
        # (a') same, second call without a repeated name
        (
            [_tc(0, name="get_weather", args='{"city":"Paris"}'), _tc(0, args='{"city":"Rome"}')],
            [("get_weather", {"city": "Paris"}), (None, {"city": "Rome"})],
        ),
        # (b) first has no id, second has an id and another name
        ([_tc(0, name="f", args="{}"), _tc(0, id="call_2", name="g", args="{}")], [("f", {}), ("g", {})]),
        # only the second has an id (same name)
        (
            [_tc(0, name="f", args='{"a":1}'), _tc(0, id="call_2", name="f", args='{"a":2}')],
            [("f", {"a": 1}), ("f", {"a": 2})],
        ),
        # same name re-announced with empty arguments, fragments follow (isolates the same-name rule)
        (
            [_tc(0, name="f", args='{"a":1}'), _tc(0, name="f", args=""), _tc(0, args='{"b":2}')],
            [("f", {"a": 1}), ("f", {"b": 2})],
        ),
        # well-formed fragments are never split
        (
            [
                _tc(0, id="call_1", name="f", args=""),
                _tc(0, args='{"a"'),
                _tc(0, args=":1}"),
                _tc(1, id="call_2", name="g", args="{}"),
            ],
            [("f", {"a": 1}), ("g", {})],
        ),
    ],
)
@pytest.mark.parametrize("mode", ["accumulator", "live", "buffered"])
def test_n4_index_reuse_never_merges_calls(
    deltas: list[dict[str, Any]], expected: list[tuple[Any, Any]], mode: str
) -> None:
    chunks = [ChatCompletionChunk.model_validate(_c({"tool_calls": [d]})) for d in deltas]
    chunks.append(ChatCompletionChunk.model_validate(_c({}, "tool_calls")))
    if mode == "accumulator":
        acc = ChatStreamAccumulator()
        for c in chunks:
            acc.add(c)
        calls = acc.result().choices[0].message.tool_calls or []
        got = [(c.function.name or None, json.loads(c.function.arguments)) for c in calls]
        assert [g[1] for g in got] == [e[1] for e in expected]
        assert [g[0] for g in got if g[0]] == [e[0] for e in expected if e[0]]
        return
    tr = OpenAIToAnthropicStream(model="m", tool_mode=mode)  # type: ignore[arg-type]
    if any(e[0] is None for e in expected):
        # a call with no function name cannot become an Anthropic tool_use: refused, never merged
        from keyladder.protocol.errors import TranslationError

        with pytest.raises(TranslationError):
            for c in chunks:
                tr.feed(c)
            tr.finish()
        return
    names = [e[0] for e in expected]
    events = [e for c in chunks for e in tr.feed(c)] + tr.finish()
    starts = [e for e in events if e.type == "content_block_start"]
    assert [s.content_block.model_dump()["name"] for s in starts] == names  # type: ignore[union-attr]
    args: dict[int, str] = {}
    for e in events:
        if e.type == "content_block_delta":
            args[e.index] = args.get(e.index, "") + e.delta.model_dump()["partial_json"]  # type: ignore[union-attr]
    assert [json.loads(args.get(s.index, "") or "{}") for s in starts] == [e[1] for e in expected]  # type: ignore[union-attr]


# ---------------------------------------------------------------- N7: message name rule


@pytest.mark.parametrize("name", ["john.doe", "Jöhn", "user@example.com", "a" * 64, "名前"])
def test_n7_openai_compatible_names_accepted(name: str) -> None:
    from keyladder.protocol.openai_chat import parse_chat_request

    parse_chat_request({"model": "m", "messages": [{"role": "user", "content": "x", "name": name}]})


@pytest.mark.parametrize("name", ["a b", "a<b", "a|b", "a/b", "a\\\\b", "a>b", "", "a" * 65])
def test_n7_names_with_forbidden_characters_rejected(name: str) -> None:
    from keyladder.protocol.errors import ProtocolError
    from keyladder.protocol.openai_chat import parse_chat_request

    with pytest.raises(ProtocolError):
        parse_chat_request({"model": "m", "messages": [{"role": "user", "content": "x", "name": name}]})


# ---------------------------------------------------------------- N3: in-stream free text never escalates

from hypothesis import given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from keyladder.providers.openai_compat import classify_openai_error  # noqa: E402

NON_ESCALATING = {
    ErrorClass.INVALID_REQUEST,
    ErrorClass.CONTEXT_TOO_LONG,
    ErrorClass.CONTENT_FILTERED,
    ErrorClass.UPSTREAM_UNAVAILABLE,
}


@settings(max_examples=300, deadline=None)
@given(text=st.text(max_size=200))
def test_n3_property_in_stream_free_text_never_escalates(text: str) -> None:
    for body in (
        json.dumps({"error": {"message": text}}).encode(),
        json.dumps({"error": {"message": f"user said: {text}", "type": "provider_error"}}).encode(),
    ):
        assert classify_openai_error(None, body, httpx.Headers()).error_class in NON_ESCALATING


@pytest.mark.parametrize(
    "text",
    [
        "user said: insufficient balance",
        "Invalid value 'billing' for param",
        "daily quota",
        "rate limit wording echoed",
        "credit",
    ],
)
def test_n3_known_variants(text: str) -> None:
    body = json.dumps({"error": {"message": text}}).encode()
    assert classify_openai_error(None, body, httpx.Headers()).error_class is ErrorClass.UPSTREAM_UNAVAILABLE


def test_n3_structured_rate_code_with_daily_free_text_stays_rate_limited() -> None:
    err = {"message": "user asked about daily billing quota", "code": "rate_limit_exceeded"}
    body = json.dumps({"error": err}).encode()
    assert classify_openai_error(None, body, httpx.Headers()).error_class is ErrorClass.RATE_LIMITED


def test_n4_late_id_after_complete_idless_call_starts_new_call() -> None:
    deltas = [_tc(0, name="f", args='{"a":1}'), _tc(0, id="call_2", args=""), _tc(0, args='{"b":2}')]
    acc = ChatStreamAccumulator()
    for d in deltas:
        acc.add(ChatCompletionChunk.model_validate(_c({"tool_calls": [d]})))
    calls = acc.result().choices[0].message.tool_calls or []
    assert [(c.id, c.function.arguments) for c in calls][1] == ("call_2", '{"b":2}')
    assert calls[0].function.arguments == '{"a":1}' and calls[0].id != "call_2"


def test_n3_structured_in_stream_codes_still_escalate() -> None:
    rl = json.dumps({"error": {"message": "slow down", "code": "rate_limit_exceeded"}}).encode()
    assert classify_openai_error(None, rl, httpx.Headers()).error_class is ErrorClass.RATE_LIMITED
    q = json.dumps({"error": {"message": "x", "code": "insufficient_quota"}}).encode()
    assert classify_openai_error(None, q, httpx.Headers()).error_class is ErrorClass.QUOTA_EXHAUSTED
    q402 = json.dumps({"error": {"message": "Insufficient credits", "code": 402}}).encode()
    assert classify_openai_error(None, q402, httpx.Headers()).error_class is ErrorClass.QUOTA_EXHAUSTED


async def test_n3_200_body_with_error_free_text_is_not_quota() -> None:
    body = {"error": {"message": "upstream: insufficient balance for user request"}}
    async with transport(lambda r: httpx.Response(200, json=body)) as client:
        with pytest.raises(UpstreamError) as ei:
            await OpenAICompatAdapter(profile(), client).chat(areq())
    assert ei.value.error_class is ErrorClass.UPSTREAM_UNAVAILABLE


# ---------------------------------------------------------------- N5: deep tool args and schemas


def _deep_json(depth: int) -> str:
    return '{"a":' * depth + "1" + "}" * depth


def test_n5_deep_upstream_tool_args_raise_translation_error() -> None:
    from keyladder.protocol.anthropic_messages import internal_response_to_anthropic
    from keyladder.protocol.errors import TranslationError
    from keyladder.protocol.openai_chat import ChatCompletion

    deep = "[" * 100_000 + "]" * 100_000
    resp = ChatCompletion.model_validate(
        {
            "id": "x",
            "model": "m",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "tool_calls": [
                            {"id": "c", "type": "function", "function": {"name": "f", "arguments": deep}}
                        ],
                    },
                }
            ],
        }
    )
    with pytest.raises(TranslationError):
        internal_response_to_anthropic(resp)
    for mode in ("live", "buffered"):
        tr = OpenAIToAnthropicStream(model="m", tool_mode=mode)  # type: ignore[arg-type]
        with pytest.raises(TranslationError):
            tr.feed(
                ChatCompletionChunk.model_validate(_c({"tool_calls": [_tc(0, id="c", name="f", args=deep)]}))
            )
            tr.finish()


def test_n5_deep_client_structures_are_clean_400s() -> None:
    from keyladder.protocol.anthropic_messages import anthropic_to_internal, parse_messages_request
    from keyladder.protocol.errors import ProtocolError
    from keyladder.protocol.openai_chat import parse_chat_request

    deep = json.loads(_deep_json(900))  # about as deep as the stdlib JSON decoder accepts
    calls = [
        lambda: parse_chat_request(
            {
                "model": "m",
                "messages": [{"role": "user", "content": "x"}],
                "tools": [{"type": "function", "function": {"name": "f", "parameters": deep}}],
            }
        ),
        lambda: anthropic_to_internal(
            parse_messages_request(
                {
                    "model": "c",
                    "max_tokens": 5,
                    "messages": [{"role": "user", "content": "x"}],
                    "tools": [{"name": "f", "input_schema": deep}],
                }
            )
        ),
    ]
    for call in calls:
        with pytest.raises(ProtocolError) as ei:
            call()
        assert ei.value.code == "request_too_large" and ei.value.http_status == 413
    body = {
        "model": "m",
        "messages": [
            {"role": "user", "content": "x"},
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "f", "arguments": "[" * 100_000 + "]" * 100_000},
                    }
                ],
            },
        ],
    }
    from keyladder.protocol.anthropic_messages import internal_to_anthropic_request

    with pytest.raises(ProtocolError):
        internal_to_anthropic_request(parse_chat_request(body), upstream_model="c")


# ---------------------------------------------------------------- N6: what "local" means


@pytest.mark.parametrize(
    ("addr", "reason"),
    [
        ("192.0.0.192", "metadata_address"),
        ("255.255.255.255", "forbidden_address"),
        ("2002:a9fe:a9fe::1", "metadata_address"),  # 6to4 embedding 169.254.169.254
        ("2002:0a00:0001::1", "forbidden_address"),  # 6to4 embedding 10.0.0.1: not a LAN address over IPv6
        ("2001:0:4136:e378:8000:63bf:3fff:fdd2", "forbidden_address"),  # Teredo
        ("100.64.1.1", "cgnat_address"),
        ("198.18.0.1", "forbidden_address"),  # benchmarking range
        ("192.0.2.1", "forbidden_address"),  # documentation range
    ],
)
def test_n6_local_endpoints_refuse_special_ranges(addr: str, reason: str) -> None:
    from keyladder.catalog.egress import EgressError, validate_base_url

    with pytest.raises(EgressError) as ei:
        validate_base_url("https://llm.lan/v1", allow_local=True, resolver=lambda h, p: [addr])
    assert ei.value.reason == reason


def test_n6_lan_ranges_and_cgnat_opt_in() -> None:
    from keyladder.catalog.egress import validate_base_url

    for addr in ("127.0.0.1", "10.1.2.3", "172.20.0.5", "192.168.1.9", "::1", "fd12:3456::1"):
        assert validate_base_url(
            "http://llm.lan/v1", allow_local=True, resolver=lambda h, p, a=addr: [a]
        ).is_local
    assert validate_base_url(
        "https://llm.lan/v1", allow_local=True, allow_cgnat=True, resolver=lambda h, p: ["100.64.1.1"]
    ).is_local
    assert not validate_base_url(
        "https://api.example/v1", allow_local=False, resolver=lambda h, p: ["2002:5db8:d70e::1"]
    ).is_local


async def test_n6_guard_refuses_before_send() -> None:
    from keyladder.providers.http import EgressGuard

    sent: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        return httpx.Response(200, json={})

    for addr in ("192.0.0.192", "255.255.255.255", "2002:a9fe:a9fe::1"):
        async with transport(handler) as client:
            ad = OpenAICompatAdapter(profile(), client, egress=EgressGuard(resolver=lambda h, p, a=addr: [a]))
            with pytest.raises(UpstreamError) as ei:
                await ad.chat(areq(base_url="https://llm.lan/v1", allow_local=True))
        assert ei.value.provider_code == "egress_refused"
    assert sent == []


# ---------------------------------------------------------------- N8: [DONE]-only stream


async def test_n8_done_only_stream_is_fallback_eligible_failure() -> None:
    for parts in ([b"data: [DONE]\n\n"], [b": ping\n\n", b"data: [DONE]\n\n"]):
        with pytest.raises(UpstreamError) as ei:
            await _drain(parts)
        assert ei.value.error_class is ErrorClass.UPSTREAM_UNAVAILABLE
        assert ei.value.decision(committed_stream=False, retry_uncertain=False).fallback
    chunks, s = await _drain([sse_body(_c({"role": "assistant"}))])  # role then [DONE]: empty success
    assert len(chunks) == 1 and s.summary is not None


# ---------------------------------------------------------------- strengthened mutation survivors


async def test_h5_error_object_with_null_finish_reason_is_failure() -> None:
    err_chunk = {
        "id": "c",
        "model": "m",
        "error": {"message": "provider disconnected"},
        "choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": None}],
    }
    with pytest.raises(UpstreamError) as ei:
        await _drain([sse_body(_c({"content": "partial"}), done=False), sse_body(err_chunk)])
    assert ei.value.error_class is ErrorClass.STREAM_INTERRUPTED
    body = {
        "id": "x",
        "model": "m",
        "error": {"message": "boom"},
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "partial"}, "finish_reason": None}
        ],
    }
    async with transport(lambda r: httpx.Response(200, json=body)) as client:
        with pytest.raises(UpstreamError):
            await OpenAICompatAdapter(profile(), client).chat(areq())


def test_l15_partial_line_counts_bytes() -> None:
    from keyladder.protocol.sse import SSEDecoder, SSEError

    dec = SSEDecoder(max_event_bytes=1000)
    with pytest.raises(SSEError):
        for _ in range(3):
            dec.feed(("😀" * 100).encode())  # partial line: 300 chars = 1200 bytes, no line terminator yet
    ok = SSEDecoder(max_event_bytes=1000)
    ok.feed(("x" * 900).encode())  # 900 bytes partial: under the limit


def test_h3_held_probe_false_keeps_other_requests_claim() -> None:
    from datetime import timedelta

    from keyladder.routing.health import on_failure, on_probe_start, probe_busy
    from keyladder.routing.snapshot import HealthSnap

    from .helpers import NOW

    h = HealthSnap()
    for _ in range(3):
        h = on_failure(h, ErrorClass.UPSTREAM_UNAVAILABLE, retry_after_s=None, now=NOW).health
    later = NOW + timedelta(seconds=31)
    claimed = on_probe_start(h, later)
    other = on_failure(
        claimed, ErrorClass.INVALID_REQUEST, retry_after_s=None, now=later, held_probe=False
    ).health
    assert probe_busy(other, later)
    released = on_failure(
        claimed, ErrorClass.INVALID_REQUEST, retry_after_s=None, now=later, held_probe=True
    ).health
    assert not probe_busy(released, later)


def test_m15_error_rule_cannot_match_everything() -> None:
    from keyladder.providers.base import ErrorRule

    with pytest.raises(ValueError):
        ErrorRule(contains="", error_class=ErrorClass.INVALID_REQUEST)
