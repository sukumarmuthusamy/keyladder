from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from keyladder.catalog.registry import get_profile
from keyladder.protocol.sse import decode_all
from keyladder.providers.base import ErrorClass, UpstreamError
from keyladder.providers.openai_compat import OpenAICompatAdapter

from .helpers import areq, chat_req

H = {"Authorization": "Bearer test"}
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lookup",
            "parameters": {
                "type": "object",
                "properties": {
                    "q": {"type": "string"},
                    "n": {"type": "integer"},
                    "kind": {"enum": ["a", "b"]},
                },
            },
        },
    }
]


def body(model: str, **kw: Any) -> dict[str, Any]:
    return {"model": model, "messages": [{"role": "user", "content": "hello there"}], **kw}


async def test_auth_required(mock_client: httpx.AsyncClient) -> None:
    r = await mock_client.post("/v1/chat/completions", json=body("mock-text"))
    assert r.status_code == 401


async def test_text_is_deterministic_with_realistic_usage(mock_client: httpx.AsyncClient) -> None:
    a = (await mock_client.post("/v1/chat/completions", json=body("mock-text"), headers=H)).json()
    b = (await mock_client.post("/v1/chat/completions", json=body("mock-text"), headers=H)).json()
    assert (
        a["choices"][0]["message"]["content"]
        == b["choices"][0]["message"]["content"]
        == "Mock reply to: hello there"
    )
    u = a["usage"]
    assert u["prompt_tokens"] > 0 and u["total_tokens"] == u["prompt_tokens"] + u["completion_tokens"]
    trunc = (
        await mock_client.post("/v1/chat/completions", json=body("mock-text", max_tokens=2), headers=H)
    ).json()
    assert trunc["choices"][0]["finish_reason"] == "length"


async def test_tool_calls_schema_args_and_ids(mock_client: httpx.AsyncClient) -> None:
    r = (
        await mock_client.post(
            "/v1/chat/completions", json=body("mock-parallel-tools", tools=TOOLS), headers=H
        )
    ).json()
    calls = r["choices"][0]["message"]["tool_calls"]
    assert len(calls) == 2 and r["choices"][0]["finish_reason"] == "tool_calls"
    assert all(c["id"].startswith("call_") and len(c["id"]) == 29 for c in calls)
    assert len({c["id"] for c in calls}) == 2
    assert json.loads(calls[0]["function"]["arguments"]) == {"q": "example", "n": 1, "kind": "a"}
    none = (
        await mock_client.post(
            "/v1/chat/completions", json=body("mock-tools", tools=TOOLS, tool_choice="none"), headers=H
        )
    ).json()
    assert none["choices"][0]["message"].get("tool_calls") is None


async def test_json_behaviours(mock_client: httpx.AsyncClient) -> None:
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    r = (
        await mock_client.post(
            "/v1/chat/completions",
            json=body(
                "mock-json",
                response_format={"type": "json_schema", "json_schema": {"name": "s", "schema": schema}},
            ),
            headers=H,
        )
    ).json()
    assert json.loads(r["choices"][0]["message"]["content"]) == {"ok": True}
    bad = (await mock_client.post("/v1/chat/completions", json=body("mock-bad-json"), headers=H)).json()
    with pytest.raises(ValueError):
        json.loads(bad["choices"][0]["message"]["content"])


async def test_streaming_sse_and_fragmented(mock_client: httpx.AsyncClient) -> None:
    r = await mock_client.post(
        "/v1/chat/completions",
        json=body("mock-text", stream=True, stream_options={"include_usage": True}),
        headers=H,
    )
    evs = decode_all([r.content])
    assert evs[-1].is_done and json.loads(evs[-2].data)["choices"] == []
    f = await mock_client.post("/v1/chat/completions", json=body("mock-fragmented", stream=True), headers=H)
    assert decode_all([f.content])[-1].is_done


@pytest.mark.parametrize(
    ("model", "status", "header"),
    [
        ("mock-429", 429, "retry-after"),
        ("mock-quota", 429, None),
        ("mock-500", 500, None),
        ("mock-401", 401, None),
        ("mock-context", 400, None),
        ("nope", 404, None),
    ],
)
async def test_error_behaviours(
    mock_client: httpx.AsyncClient, model: str, status: int, header: str | None
) -> None:
    r = await mock_client.post("/v1/chat/completions", json=body(model), headers=H)
    assert r.status_code == status and "error" in r.json()
    if header:
        assert r.headers[header] == "7"


async def test_scenario_queue_requests_and_reset(mock_client: httpx.AsyncClient) -> None:
    q = await mock_client.post(
        "/_mock/scenario",
        json={
            "model": "mock-text",
            "steps": [
                {"behavior": "mock-429"},
                {"status": 503, "json": {"error": {"message": "down"}}, "headers": {"retry-after": "1"}},
            ],
        },
    )
    assert q.json() == {"queued": 2}
    assert (
        await mock_client.post("/v1/chat/completions", json=body("mock-text"), headers=H)
    ).status_code == 429
    r2 = await mock_client.post("/v1/chat/completions", json=body("mock-text"), headers=H)
    assert r2.status_code == 503 and r2.headers["retry-after"] == "1"
    assert (
        await mock_client.post("/v1/chat/completions", json=body("mock-text"), headers=H)
    ).status_code == 200
    reqs = (await mock_client.get("/_mock/requests")).json()["requests"]
    assert len(reqs) == 3 and all("authorization" not in r["headers"] for r in reqs)
    assert reqs[0]["body"]["model"] == "mock-text"
    assert (
        await mock_client.post("/_mock/scenario", json={"model": "x", "steps": [{"behavior": "bogus"}]})
    ).status_code == 400
    await mock_client.post("/_mock/reset")
    assert (await mock_client.get("/_mock/requests")).json()["requests"] == []


async def test_models_embeddings_and_slow(mock_client: httpx.AsyncClient) -> None:
    m = (await mock_client.get("/v1/models", headers=H)).json()
    assert m["object"] == "list" and "mock-tools" in [d["id"] for d in m["data"]]
    am = (await mock_client.get("/v1/models", headers={**H, "anthropic-version": "2023-06-01"})).json()
    assert am["has_more"] is False and am["data"][0]["type"] == "model"
    e = (
        await mock_client.post(
            "/v1/embeddings", json={"model": "mock-embed", "input": ["a", "b"], "dimensions": 4}, headers=H
        )
    ).json()
    assert len(e["data"]) == 2 and len(e["data"][0]["embedding"]) == 4 and e["usage"]["prompt_tokens"] == 2
    assert (
        await mock_client.post("/v1/chat/completions", json=body("mock-slow-5"), headers=H)
    ).status_code == 200


async def test_openai_compat_adapter_against_mock_profile(mock_client: httpx.AsyncClient) -> None:
    ad = OpenAICompatAdapter(get_profile("mock"), mock_client)

    def r(model: str, **kw: Any):  # type: ignore[no-untyped-def]
        return areq(chat_req(model=model, **kw), upstream_model=model, base_url="http://mock/v1")

    ok = await ad.chat(r("mock-text"))
    assert ok.rate_limit is not None and ok.rate_limit.limit_requests == 1000
    expectations = {
        "mock-429": ErrorClass.RATE_LIMITED,
        "mock-quota": ErrorClass.QUOTA_EXHAUSTED,
        "mock-500": ErrorClass.UPSTREAM_UNAVAILABLE,
        "mock-401": ErrorClass.AUTH_FAILED,
        "mock-context": ErrorClass.CONTEXT_TOO_LONG,
        "mock-malformed": ErrorClass.MALFORMED_RESPONSE,
        "unknown-model": ErrorClass.MODEL_NOT_FOUND,
    }
    for model, ec in expectations.items():
        with pytest.raises(UpstreamError) as ei:
            await ad.chat(r(model))
        assert ei.value.error_class is ec, model
    with pytest.raises(UpstreamError) as ei:
        async with ad.chat_stream(r("mock-stream-cut", stream=True)) as s:
            async for _ in s:
                pass
    assert ei.value.error_class is ErrorClass.STREAM_INTERRUPTED
    with pytest.raises(UpstreamError) as ei:
        async with ad.chat_stream(r("mock-malformed", stream=True)) as s:
            async for _ in s:
                pass
    # pre-commit (nothing yielded yet) it is malformed_response; after the first yielded chunk it is
    # stream_interrupted. Which one depends on transport chunking (ASGITransport buffers the whole body).
    assert ei.value.error_class in (ErrorClass.MALFORMED_RESPONSE, ErrorClass.STREAM_INTERRUPTED)


async def test_l12_control_token_header_scrub_and_bounded_samples() -> None:
    from keyladder.mock_upstream.server import MockConfig, create_app, sample_from_schema

    app = create_app(MockConfig(control_token="tok"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mock") as c:
        assert (await c.get("/_mock/requests")).status_code == 401
        assert (await c.post("/_mock/reset")).status_code == 401
        ctl = {"x-mock-control-token": "tok"}
        bad = await c.post(
            "/_mock/scenario", json={"model": "m", "steps": [{"delay_ms": "soon"}]}, headers=ctl
        )
        assert bad.status_code == 400
        await c.post(
            "/v1/chat/completions",
            json=body("mock-text"),
            headers={**H, "X-Custom-Key": "s3cret", "X-Session-Token": "t", "X-Trace": "ok"},
        )
        rec = (await c.get("/_mock/requests", headers=ctl)).json()["requests"][-1]["headers"]
        assert "x-custom-key" not in rec and "x-session-token" not in rec and rec["x-trace"] == "ok"
    assert (
        len(sample_from_schema({"type": "array", "minItems": 100_000_000, "items": {"type": "integer"}}))
        == 16
    )
