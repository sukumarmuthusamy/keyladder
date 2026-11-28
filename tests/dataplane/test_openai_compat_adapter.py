from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from keyladder.protocol.openai_chat import ChatStreamAccumulator
from keyladder.providers.base import AuthScheme, ErrorClass, UpstreamError, UsageConfidence
from keyladder.providers.openai_compat import (
    OpenAICompatAdapter,
    UnsupportedByProfile,
    apply_param_policy,
    build_chat_body,
    classify_openai_error,
)

from .helpers import RecordingStream, areq, chat_req, chunk, profile, sse_body, transport

OK_BODY = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 1,
    "model": "up-model",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
}


def capture() -> tuple[list[httpx.Request], Any]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json=OK_BODY,
            headers={"x-ratelimit-limit-requests": "10", "x-ratelimit-remaining-requests": "9"},
        )

    return seen, handler


# ---------------------------------------------------------------- request building


def test_body_renames_drops_passthrough_and_stream_options() -> None:
    p = profile(
        rename_params={"max_tokens": "max_completion_tokens"},
        drop_params=frozenset({"seed", "messages[].name"}),
        passthrough_params=frozenset({"top_k"}),
        model_prefix="models/",
    )
    req = chat_req(
        max_tokens=5,
        seed=3,
        logit_bias={"1": 1},
        messages=[{"role": "user", "content": "x", "name": "bob"}],
        stream=True,
        stream_options={"include_usage": False},
    )
    req = req.with_passthrough({"logit_bias": {"1": 1}, "top_k": 4})
    body, adj = build_chat_body(req, p, "gemini-x", stream=True)
    assert body["model"] == "models/gemini-x"
    assert body["max_completion_tokens"] == 5 and "max_tokens" not in body
    assert "seed" not in body and "name" not in body["messages"][0]
    assert body["top_k"] == 4 and "logit_bias" not in body
    assert body["stream_options"] == {"include_usage": True}
    assert set(adj) == {
        "dropped:messages[].name",
        "dropped:seed",
        "dropped_passthrough:logit_bias",
        "renamed:max_tokens->max_completion_tokens",
    }
    assert req.seed == 3 and req.messages[0].name == "bob"  # original untouched


def test_no_stream_usage_profile_and_non_stream_body() -> None:
    body, adj = build_chat_body(chat_req(stream=True), profile(supports_stream_usage=False), "m", stream=True)
    assert "stream_options" not in body and "stream_usage_unsupported:estimated" in adj
    body, _ = build_chat_body(
        chat_req(stream=True, stream_options={"include_usage": True}), profile(), "m", stream=False
    )
    assert "stream" not in body and "stream_options" not in body


def test_reject_params_raise_before_dispatch() -> None:
    with pytest.raises(UnsupportedByProfile) as ei:
        apply_param_policy(chat_req(logprobs=True), profile(reject_params=frozenset({"logprobs"})))
    assert ei.value.error_class is ErrorClass.INVALID_REQUEST and ei.value.request_sent is False
    assert ei.value.provider_code == "unsupported_by_profile"
    # unset rejected params are fine
    assert apply_param_policy(chat_req(), profile(reject_params=frozenset({"logprobs"})))[1] == []


async def test_headers_auth_and_no_secret_leak_and_optional_headers() -> None:
    seen, handler = capture()
    p = profile(extra_headers={"X-Always": "1"}, optional_headers={"X-Title": "Keyladder"})
    async with transport(handler) as client:
        ad = OpenAICompatAdapter(p, client)
        res = await ad.chat(
            areq(extra_headers={"Authorization": "Bearer evil", "X-Request-Id": "t", "X-Trace": "dropped"})
        )
        await ad.chat(areq(send_optional_headers=True))
    h = seen[0].headers
    assert h["authorization"] == "Bearer sk-testsecret1234567890"
    assert h["x-always"] == "1" and h["x-request-id"] == "t" and "x-title" not in h and "x-trace" not in h
    assert seen[1].headers["x-title"] == "Keyladder"
    assert str(seen[0].url) == "https://upstream.test/v1/chat/completions"
    assert res.usage.confidence is UsageConfidence.OBSERVED and res.usage.total_tokens == 7
    assert res.rate_limit is not None and res.rate_limit.remaining_requests == 9
    assert res.response.choices[0].message.content == "hello" and res.http_status == 200


async def test_custom_header_auth_and_no_auth() -> None:
    seen, handler = capture()
    async with transport(handler) as client:
        await OpenAICompatAdapter(
            profile(auth=AuthScheme(kind="header", header_name="api-key", prefix="")), client
        ).chat(areq())
        await OpenAICompatAdapter(profile(auth=AuthScheme(kind="none")), client).chat(areq())
    assert seen[0].headers["api-key"] == "sk-testsecret1234567890" and "authorization" not in seen[0].headers
    assert "authorization" not in seen[1].headers


# ---------------------------------------------------------------- error classification

_FX = Path(__file__).parent / "fixtures" / "provider_errors"
GEMINI_MINUTE = json.dumps(json.loads((_FX / "gemini_429_free_tier_per_minute.json").read_text())["body"])
GEMINI_DAY = json.dumps(json.loads((_FX / "gemini_429_free_tier_per_day.json").read_text())["body"])

CASES = [
    (401, {"error": {"message": "Incorrect API key", "code": "invalid_api_key"}}, ErrorClass.AUTH_FAILED),
    (
        400,
        {
            "error": {
                "message": "API key not valid.",
                "status": "INVALID_ARGUMENT",
                "details": [
                    {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID"}
                ],
            }
        },
        ErrorClass.AUTH_FAILED,
    ),
    # free text alone never escalates a 400 (review H4)
    (
        400,
        {"error": {"message": "API key not valid. Please pass a valid API key."}},
        ErrorClass.INVALID_REQUEST,
    ),
    (403, {"error": {"message": "not allowed"}}, ErrorClass.PERMISSION_DENIED),
    (402, {"error": {"message": "Insufficient credits"}}, ErrorClass.QUOTA_EXHAUSTED),
    (
        404,
        {"error": {"message": "The model `x` does not exist", "code": "model_not_found"}},
        ErrorClass.MODEL_NOT_FOUND,
    ),
    (400, {"error": {"message": "model 'x' not found"}}, ErrorClass.INVALID_REQUEST),
    (400, {"error": {"message": "unknown model", "code": "model_not_found"}}, ErrorClass.MODEL_NOT_FOUND),
    (
        429,
        {"error": {"message": "Rate limit reached for requests", "code": "rate_limit_exceeded"}},
        ErrorClass.RATE_LIMITED,
    ),
    (
        429,
        {"error": {"message": "You exceeded your current quota", "code": "insufficient_quota"}},
        ErrorClass.QUOTA_EXHAUSTED,
    ),
    (429, {"error": {"message": "Your credit balance is too low"}}, ErrorClass.QUOTA_EXHAUSTED),
    (429, GEMINI_MINUTE, ErrorClass.RATE_LIMITED),
    (429, GEMINI_DAY, ErrorClass.QUOTA_EXHAUSTED),
    (
        400,
        {
            "error": {
                "message": "This model's maximum context length is 8192 tokens",
                "code": "context_length_exceeded",
            }
        },
        ErrorClass.CONTEXT_TOO_LONG,
    ),
    (413, {"error": {"message": "too large"}}, ErrorClass.CONTEXT_TOO_LONG),
    (
        400,
        {"error": {"message": "Output blocked by content filtering policy", "code": "content_filter"}},
        ErrorClass.CONTENT_FILTERED,
    ),
    (400, {"error": {"message": "bad param temperature"}}, ErrorClass.INVALID_REQUEST),
    (422, {"detail": "unprocessable"}, ErrorClass.INVALID_REQUEST),
    (500, {"error": {"message": "internal"}}, ErrorClass.UPSTREAM_UNAVAILABLE),
    (503, "upstream connect error", ErrorClass.UPSTREAM_UNAVAILABLE),
    (529, {"error": {"message": "overloaded"}}, ErrorClass.UPSTREAM_UNAVAILABLE),
    (302, "", ErrorClass.UPSTREAM_UNAVAILABLE),
]


@pytest.mark.parametrize(("status", "body", "expected"), CASES)
async def test_http_error_classification(status: int, body: Any, expected: ErrorClass) -> None:
    raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        headers = {"location": "https://evil.test/"} if status == 302 else {}
        return httpx.Response(status, content=raw, headers=headers)

    async with transport(handler) as client:
        with pytest.raises(UpstreamError) as ei:
            await OpenAICompatAdapter(profile(), client).chat(areq())
    assert ei.value.error_class is expected
    assert ei.value.http_status == status


def test_retry_after_from_header_and_body_hint() -> None:
    e = classify_openai_error(429, b'{"error":{"message":"slow down"}}', httpx.Headers({"retry-after": "12"}))
    assert e.error_class is ErrorClass.RATE_LIMITED and e.retry_after_s == 12
    g = classify_openai_error(429, GEMINI_MINUTE.encode(), httpx.Headers())
    assert g.retry_after_s == 28


def test_error_message_scrubbed_of_secret() -> None:
    body = b'{"error":{"message":"Incorrect API key provided: sk-testsecret1234567890"}}'
    e = classify_openai_error(401, body, httpx.Headers(), secrets=("sk-testsecret1234567890",))
    assert "sk-testsecret" not in e.safe_message and "[REDACTED]" in e.safe_message


@pytest.mark.parametrize(
    ("exc", "expected", "sent"),
    [
        (httpx.ConnectTimeout("t"), ErrorClass.CONNECT_TIMEOUT, False),
        (httpx.PoolTimeout("t"), ErrorClass.CONNECT_TIMEOUT, False),
        (httpx.ConnectError("refused"), ErrorClass.CONNECT_ERROR, False),
        (httpx.ReadTimeout("t"), ErrorClass.READ_TIMEOUT, True),
        (httpx.WriteTimeout("t"), ErrorClass.CONNECT_ERROR, False),
        (httpx.RemoteProtocolError("bad"), ErrorClass.READ_TIMEOUT, True),
        (httpx.ReadError("reset"), ErrorClass.READ_TIMEOUT, True),
    ],
)
async def test_transport_errors_by_phase(exc: Exception, expected: ErrorClass, sent: bool) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    async with transport(handler) as client:
        with pytest.raises(UpstreamError) as ei:
            await OpenAICompatAdapter(profile(), client).chat(areq())
    assert ei.value.error_class is expected and ei.value.request_sent is sent


async def test_expired_deadline_never_dispatches() -> None:
    seen, handler = capture()
    async with transport(handler) as client:
        with pytest.raises(UpstreamError) as ei:
            await OpenAICompatAdapter(profile(), client).chat(areq(deadline=time.monotonic() - 1))
    assert ei.value.error_class is ErrorClass.CONNECT_TIMEOUT and not seen


@pytest.mark.parametrize(
    "content",
    [
        b"not json",
        b"[]",
        json.dumps({"id": "x", "model": "m", "choices": []}).encode(),
        json.dumps({"id": "x", "model": "m", "choices": [{"index": 0}]}).encode(),
        json.dumps({"id": "x", "model": "m", "choices": [{"message": {"content": 5}}]}).encode(),
    ],
)
async def test_malformed_responses(content: bytes) -> None:
    async with transport(lambda r: httpx.Response(200, content=content)) as client:
        with pytest.raises(UpstreamError) as ei:
            await OpenAICompatAdapter(profile(), client).chat(areq())
    assert ei.value.error_class is ErrorClass.MALFORMED_RESPONSE


async def test_200_with_error_object_is_classified() -> None:
    body = {"error": {"message": "Rate limit exceeded", "code": 429}}
    async with transport(lambda r: httpx.Response(200, json=body)) as client:
        with pytest.raises(UpstreamError) as ei:
            await OpenAICompatAdapter(profile(), client).chat(areq())
    assert ei.value.error_class is ErrorClass.RATE_LIMITED


async def test_missing_usage_is_estimated_and_finish_reason_normalized() -> None:
    body = {
        "id": "x",
        "model": "m",
        "choices": [{"message": {"content": "abc", "tool_calls": []}, "finish_reason": "eos"}],
    }
    async with transport(lambda r: httpx.Response(200, json=body)) as client:
        res = await OpenAICompatAdapter(profile(), client).chat(areq())
    assert res.usage.confidence is UsageConfidence.ESTIMATED and res.usage.input_tokens > 0
    assert res.response.choices[0].finish_reason == "stop"
    assert "usage_estimated" in res.adjustments and "finish_reason_normalized:eos" in res.adjustments


async def test_redirects_are_never_followed() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(307, headers={"location": "http://169.254.169.254/latest"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        with pytest.raises(UpstreamError):
            await OpenAICompatAdapter(profile(), client).chat(areq())
        with pytest.raises(UpstreamError):
            async with OpenAICompatAdapter(profile(), client).chat_stream(areq(chat_req(stream=True))):
                pass
    assert calls == ["https://upstream.test/v1/chat/completions"] * 2


# ---------------------------------------------------------------- streaming


def stream_handler(
    parts: list[bytes],
    status: int = 200,
    ctype: str = "text/event-stream",
    rec: list[RecordingStream] | None = None,
    **kw: Any,
):  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response:
        s = RecordingStream(parts, **kw)
        if rec is not None:
            rec.append(s)
        return httpx.Response(status, stream=s, headers={"content-type": ctype})

    return handler


TOOL_STREAM = [
    chunk(""),
    chunk(
        tool_calls=[
            {"index": 0, "id": "call_1", "type": "function", "function": {"name": "f", "arguments": ""}}
        ]
    ),
    chunk(tool_calls=[{"index": 0, "function": {"arguments": '{"city"'}}]),
    chunk(tool_calls=[{"index": 0, "function": {"arguments": ':"Paris"}'}}]),
    chunk(
        tool_calls=[
            {"index": 1, "id": "call_2", "type": "function", "function": {"name": "g", "arguments": "{}"}}
        ]
    ),
    chunk(finish="tool_calls"),
    chunk(choices=False, usage={"prompt_tokens": 11, "completion_tokens": 6, "total_tokens": 17}),
]


async def collect(adapter: OpenAICompatAdapter, req: Any) -> tuple[list[Any], Any]:
    out = []
    async with adapter.chat_stream(req) as s:
        async for c in s:
            out.append(c)
    return out, s


@pytest.mark.parametrize("piece", [1, 7, 10_000])
async def test_stream_tool_call_assembly_any_fragmentation(piece: int) -> None:
    raw = sse_body(*TOOL_STREAM)
    parts = [raw[i : i + piece] for i in range(0, len(raw), piece)]
    async with transport(stream_handler(parts)) as client:
        chunks, s = await collect(
            OpenAICompatAdapter(profile(), client),
            areq(chat_req(stream=True, stream_options={"include_usage": True})),
        )
    acc = ChatStreamAccumulator()
    for c in chunks:
        acc.add(c)
    res = acc.result()
    calls = res.choices[0].message.tool_calls or []
    assert [(c.id, c.function.name, c.function.arguments) for c in calls] == [
        ("call_1", "f", '{"city":"Paris"}'),
        ("call_2", "g", "{}"),
    ]
    assert chunks[-1].is_usage_only
    assert s.summary is not None and s.summary.usage.total_tokens == 17
    assert s.summary.usage.confidence is UsageConfidence.OBSERVED and s.summary.finish_reason == "tool_calls"


async def test_usage_chunk_swallowed_when_client_did_not_ask() -> None:
    parts = [
        sse_body(
            chunk("hi"),
            chunk(finish="stop", usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}),
            chunk(choices=False, usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}),
        )
    ]
    async with transport(stream_handler(parts)) as client:
        chunks, s = await collect(OpenAICompatAdapter(profile(), client), areq(chat_req(stream=True)))
    assert all(c.choices for c in chunks) and all(c.usage is None for c in chunks)
    assert s.summary.usage.total_tokens == 2


async def test_usage_synthesized_when_upstream_sends_none() -> None:
    parts = [sse_body(chunk("hello world"), chunk(finish="stop"))]
    async with transport(stream_handler(parts)) as client:
        chunks, s = await collect(
            OpenAICompatAdapter(profile(supports_stream_usage=False), client),
            areq(chat_req(stream=True, stream_options={"include_usage": True})),
        )
    assert chunks[-1].is_usage_only and chunks[-1].usage.completion_tokens > 0
    assert s.summary.usage.confidence is UsageConfidence.ESTIMATED
    assert "usage_estimated" in s.summary.adjustments


async def test_premature_eof_is_stream_interrupted() -> None:
    parts = [sse_body(chunk("partial"), done=False)]
    async with transport(stream_handler(parts)) as client:
        got = []
        with pytest.raises(UpstreamError) as ei:
            async with OpenAICompatAdapter(profile(), client).chat_stream(areq(chat_req(stream=True))) as s:
                async for c in s:
                    got.append(c)
    assert ei.value.error_class is ErrorClass.STREAM_INTERRUPTED and len(got) == 1


async def test_finish_reason_without_done_is_complete() -> None:
    parts = [sse_body(chunk("x"), chunk(finish="stop"), done=False)]
    async with transport(stream_handler(parts)) as client:
        _chunks, s = await collect(OpenAICompatAdapter(profile(), client), areq(chat_req(stream=True)))
    assert s.summary is not None and s.summary.finish_reason == "stop"


async def test_stream_error_event_before_output_is_classified() -> None:
    parts = [b'data: {"error": {"message": "Rate limit exceeded", "code": 429}}\n\n']
    async with transport(stream_handler(parts)) as client:
        with pytest.raises(UpstreamError) as ei:
            await collect(OpenAICompatAdapter(profile(), client), areq(chat_req(stream=True)))
    assert ei.value.error_class is ErrorClass.RATE_LIMITED


async def test_malformed_stream_before_and_after_first_chunk() -> None:
    async with transport(stream_handler([b"data: {nope\n\n"])) as client:
        with pytest.raises(UpstreamError) as ei:
            await collect(OpenAICompatAdapter(profile(), client), areq(chat_req(stream=True)))
    assert ei.value.error_class is ErrorClass.MALFORMED_RESPONSE
    async with transport(stream_handler([sse_body(chunk("ok"), done=False), b"data: {nope\n\n"])) as client:
        with pytest.raises(UpstreamError) as ei:
            await collect(OpenAICompatAdapter(profile(), client), areq(chat_req(stream=True)))
    assert ei.value.error_class is ErrorClass.STREAM_INTERRUPTED


async def test_stream_http_error_and_non_sse_body() -> None:
    async with transport(
        stream_handler([b'{"error":{"message":"bad key"}}'], status=401, ctype="application/json")
    ) as client:
        with pytest.raises(UpstreamError) as ei:
            async with OpenAICompatAdapter(profile(), client).chat_stream(areq(chat_req(stream=True))):
                pass
    assert ei.value.error_class is ErrorClass.AUTH_FAILED
    async with transport(stream_handler([json.dumps(OK_BODY).encode()], ctype="application/json")) as client:
        with pytest.raises(UpstreamError) as ei:
            async with OpenAICompatAdapter(profile(), client).chat_stream(areq(chat_req(stream=True))):
                pass
    assert ei.value.error_class is ErrorClass.MALFORMED_RESPONSE


async def test_cancellation_closes_upstream() -> None:
    rec: list[RecordingStream] = []
    parts = [sse_body(chunk("a"), done=False), sse_body(chunk("b"), done=False), sse_body(chunk("c"))]
    async with transport(stream_handler(parts, rec=rec, hang_after=True)) as client:
        async with OpenAICompatAdapter(profile(), client).chat_stream(areq(chat_req(stream=True))) as s:
            async for _c in s:
                break  # consumer stops after the first chunk
        assert s.closed
    assert rec[0].closed and rec[0].yielded == 1


async def test_first_byte_timeout_and_mid_stream_stall() -> None:
    async with transport(stream_handler([], hang_after=True)) as client:
        with pytest.raises(UpstreamError) as ei:
            await collect(
                OpenAICompatAdapter(profile(), client), areq(chat_req(stream=True), first_byte_timeout_s=0.05)
            )
    assert ei.value.error_class is ErrorClass.READ_TIMEOUT
    rec: list[RecordingStream] = []
    async with transport(
        stream_handler([sse_body(chunk("a"), done=False)], rec=rec, hang_after=True)
    ) as client:
        with pytest.raises(UpstreamError) as ei:
            await collect(
                OpenAICompatAdapter(profile(), client),
                areq(chat_req(stream=True), deadline=time.monotonic() + 0.2),
            )
    assert ei.value.error_class is ErrorClass.STREAM_INTERRUPTED and rec[0].closed


async def test_mid_stream_transport_error_is_interrupted() -> None:
    class Boom(httpx.AsyncByteStream):
        async def __aiter__(self):  # type: ignore[no-untyped-def,override]
            yield sse_body(chunk("a"), done=False)
            raise httpx.RemoteProtocolError("peer closed")

    async with transport(
        lambda r: httpx.Response(200, stream=Boom(), headers={"content-type": "text/event-stream"})
    ) as client:
        with pytest.raises(UpstreamError) as ei:
            await collect(OpenAICompatAdapter(profile(), client), areq(chat_req(stream=True)))
    assert ei.value.error_class is ErrorClass.STREAM_INTERRUPTED


# ---------------------------------------------------------------- models, credentials, embeddings


async def test_list_models_and_credential_check() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/key"):
            if request.headers.get("authorization") != "Bearer good":
                return httpx.Response(401, json={"error": {"message": "No auth credentials found"}})
            return httpx.Response(200, json={"data": {"label": "k"}})
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "models/gemini-x", "owned_by": "google"},
                    {
                        "id": "y",
                        "context_length": 8192,
                        "supported_parameters": ["tools"],
                        "pricing": {"prompt": "0"},
                    },
                    {"bad": True},
                ]
            },
        )

    async with transport(handler) as client:
        ad = OpenAICompatAdapter(profile(model_prefix="models/"), client)
        models = await ad.list_models(secret="s", base_url="https://upstream.test/v1")
        assert [m.id for m in models] == ["gemini-x", "y"]
        assert models[1].context_window == 8192 and models[1].supported_parameters == ("tools",)
        ok = await ad.check_credential(secret="s", base_url="https://upstream.test/v1")
        assert ok.ok and ok.model_count == 2
        orr = OpenAICompatAdapter(profile(credential_check_path="/key"), client)
        assert (await orr.check_credential(secret="good", base_url="https://upstream.test/v1")).ok
        bad = await orr.check_credential(secret="nope", base_url="https://upstream.test/v1")
        assert not bad.ok and bad.error_class is ErrorClass.AUTH_FAILED


async def test_embeddings_passthrough_and_unsupported() -> None:
    from keyladder.protocol.openai_chat import EmbeddingsRequest
    from keyladder.providers.base import EmbeddingsAdapterRequest

    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["model"] == "emb"
        return httpx.Response(
            200,
            json={
                "object": "list",
                "model": "emb",
                "data": [{"object": "embedding", "index": 0, "embedding": [0.1]}],
                "usage": {"prompt_tokens": 3, "total_tokens": 3},
            },
        )

    er = EmbeddingsAdapterRequest(
        request=EmbeddingsRequest(model="e", input="hi"),
        upstream_model="emb",
        secret="s",
        base_url="https://upstream.test/v1",
    )
    async with transport(handler) as client:
        res = await OpenAICompatAdapter(profile(supports_embeddings=True), client).embeddings(er)
        assert res.usage.input_tokens == 3 and res.response.data[0].embedding == [0.1]
        with pytest.raises(UnsupportedByProfile):
            await OpenAICompatAdapter(profile(), client).embeddings(er)
