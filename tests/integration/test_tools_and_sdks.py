"""Tool-call round trips through the real SDKs; /v1/models; embeddings."""

from __future__ import annotations

import json
from typing import Any

from tests.integration.harness import CAPS_EMBED, Harness, model_doc
from tests.integration.test_fallback_policy import TOOLS

A_TOOLS: list[Any] = [
    {
        "name": "get_weather",
        "description": "Weather for a city",
        "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
    }
]


async def test_openai_sdk_tool_round_trip_keeps_ids(ladder: Harness) -> None:
    h = ladder
    client = h.openai(h.keys["app"])
    msgs: list[Any] = [{"role": "user", "content": "weather in Paris?"}]
    r1 = await client.chat.completions.create(model="auto", messages=msgs, tools=TOOLS)
    assert r1.choices[0].finish_reason == "tool_calls"
    calls = r1.choices[0].message.tool_calls or []
    assert len(calls) == 1 and calls[0].id.startswith("call_")
    assert json.loads(calls[0].function.arguments) == {"city": "example"}  # type: ignore[union-attr]
    upstream_id = h.upstream_requests("nvidia")  # served by the first tool-capable rung
    assert len(upstream_id) == 1
    msgs.append(r1.choices[0].message.model_dump(exclude_none=True))
    msgs.append({"role": "tool", "tool_call_id": calls[0].id, "content": "sunny"})
    r2 = await client.chat.completions.create(model="auto", messages=msgs, tools=TOOLS)
    assert r2.choices[0].message.content == "Tool result received: sunny"
    sent = h.upstream_requests("nvidia")[-1]["body"]["messages"]
    assert sent[1]["tool_calls"][0]["id"] == calls[0].id and sent[2]["tool_call_id"] == calls[0].id


async def test_openai_sdk_streaming_tool_call(ladder: Harness) -> None:
    h = ladder
    client = h.openai(h.keys["app"])
    stream = await client.chat.completions.create(
        model="auto", messages=[{"role": "user", "content": "x"}], tools=TOOLS, stream=True
    )
    name, args, ids, finish = None, "", set(), None
    async for ev in stream:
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
    assert finish == "tool_calls"


async def test_anthropic_sdk_tool_round_trip(ladder: Harness) -> None:
    h = ladder
    client = h.anthropic(h.keys["app"])
    msgs: list[Any] = [{"role": "user", "content": "weather in Paris?"}]
    m1 = await client.messages.create(model="auto", max_tokens=128, messages=msgs, tools=A_TOOLS)
    assert m1.stop_reason == "tool_use"
    tool_use = next(b for b in m1.content if b.type == "tool_use")
    assert tool_use.name == "get_weather" and tool_use.input == {"city": "example"}
    msgs.append({"role": "assistant", "content": [b.model_dump(exclude_none=True) for b in m1.content]})
    msgs.append(
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tool_use.id, "content": "sunny"}]}
    )
    m2 = await client.messages.create(model="auto", max_tokens=128, messages=msgs, tools=A_TOOLS)
    assert m2.stop_reason == "end_turn"
    assert m2.content[0].type == "text" and m2.content[0].text == "Tool result received: sunny"
    sent = h.upstream_requests("nvidia")[-1]["body"]["messages"]
    assert any(m.get("tool_call_id") == tool_use.id for m in sent)


async def test_anthropic_accepts_bearer_and_x_api_key(ladder: Harness) -> None:
    h = ladder
    body = {"model": "auto", "max_tokens": 32, "messages": [{"role": "user", "content": "hi"}]}
    for headers in ({"x-api-key": h.keys["app"]}, {"authorization": f"Bearer {h.keys['app']}"}):
        r = await h.client.post(
            "/v1/messages", json=body, headers={**headers, "anthropic-version": "2023-06-01"}
        )
        assert r.status_code == 200, r.text
        assert r.json()["type"] == "message" and r.json()["model"] == "mock-text"
    r = await h.client.post("/v1/messages", json=body, headers={"x-api-key": "kl-nope"})
    assert r.status_code == 401 and r.json()["type"] == "error" and r.json()["request_id"]


async def test_models_endpoint_lists_only_what_the_key_may_use(ladder: Harness) -> None:
    h = ladder
    r = await h.client.get("/v1/models", headers={"authorization": f"Bearer {h.keys['app']}"})
    assert r.status_code == 200
    data = r.json()["data"]
    ids = {d["id"] for d in data}
    assert {"auto", "free", "fast", "cheap", "reliable"} <= ids
    assert "gemini/mock-text" in ids and "groq/mock-json" in ids
    entry = next(d for d in data if d["id"] == "nvidia/mock-tools")
    assert entry["object"] == "model" and entry["keyladder"]["capabilities"]["tools"] == "documented"
    limited, _ = await h.create_key("app", name="free-only", allowed_routes=["free"])
    r = await h.client.get("/v1/models", headers={"authorization": f"Bearer {limited}"})
    assert [d["id"] for d in r.json()["data"]] == ["free"]
    # and a route-scoped key cannot pin a concrete model
    r = await h.chat(limited, {"model": "gemini/mock-text", "messages": [{"role": "user", "content": "x"}]})
    assert r.status_code in (400, 403)


async def test_embeddings_only_on_embedding_deployments(h: Harness) -> None:
    await h.apply(
        {
            "projects": [{"slug": "app", "name": "App"}],
            "models": [model_doc("mock", "mock-embed", CAPS_EMBED, max_output_tokens=1)],
            "credentials": [
                {
                    "provider": "mock",
                    "name": "mock-a",
                    "secret": "${SECRET_MOCK_A}",
                    "models": [{"model": "mock-text", "rank": 0}, {"model": "mock-embed", "rank": 1}],
                }
            ],
        }
    )
    token, _ = await h.create_key("app")
    r = await h.client.post(
        "/v1/embeddings",
        json={"model": "auto", "input": ["hello", "world"]},
        headers={"authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["data"]) == 2 and body["model"] == "mock-embed"
    assert r.headers["x-keyladder-model"] == "mock-embed"
    assert h.upstream_requests("mock", "/embeddings")[0]["model"] == "mock-embed"
    row = (await h.ledger())[0]
    assert row.state == "settled" and row.settled_input_tokens > 0
    r = await h.client.post(
        "/v1/embeddings",
        json={"model": "mock/mock-text", "input": "x"},
        headers={"authorization": f"Bearer {token}"},
    )
    assert r.status_code == 400 and "missing_capability:embeddings" in r.json()["error"]["message"]
