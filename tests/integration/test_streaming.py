"""Streaming: usage, pre-commit fallback, mid-stream failure (no replay), client cancellation."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx

from keyladder.mock_upstream.server import MockConfig
from tests.dataplane.helpers import RecordingStream
from tests.integration.conftest import ladder_doc
from tests.integration.harness import Harness, harness

HI = {"model": "auto", "messages": [{"role": "user", "content": "hello there"}]}


def sse_data(text: str) -> list[Any]:
    out: list[Any] = []
    for line in text.splitlines():
        if line.startswith("data: "):
            payload = line[6:]
            out.append(payload if payload == "[DONE]" else json.loads(payload))
    return out


async def test_stream_success_with_usage_via_openai_sdk(ladder: Harness) -> None:
    h = ladder
    client = h.openai(h.keys["app"])
    stream = await client.chat.completions.create(
        model="auto",
        messages=[{"role": "user", "content": "hello there"}],
        stream=True,
        stream_options={"include_usage": True},
    )
    text, usage, models = "", None, set()
    async for chunk in stream:
        models.add(chunk.model)
        if chunk.choices and chunk.choices[0].delta.content:
            text += chunk.choices[0].delta.content
        if chunk.usage is not None:
            usage = chunk.usage
    assert text == "Mock reply to: hello there"
    assert usage is not None and usage.total_tokens > 0
    assert models == {"mock-text"}
    rows = await h.ledger()
    assert len(rows) == 1 and rows[0].state == "settled" and rows[0].usage_confidence == "observed"
    assert rows[0].settled_output_tokens == usage.completion_tokens
    trace = (await h.traces())[0]
    assert trace.stream and trace.status == "success"


async def test_stream_429_before_first_byte_falls_back(ladder: Harness) -> None:
    h = ladder
    h.queue("gemini", "mock-text", {"behavior": "mock-429"})
    async with h.client.stream(
        "POST",
        "/v1/chat/completions",
        json={**HI, "stream": True},
        headers={"authorization": f"Bearer {h.keys['app']}"},
    ) as r:
        assert r.status_code == 200
        assert r.headers["x-keyladder-credential"] == "Gemini-Secondary"
        assert r.headers["x-keyladder-attempts"] == "2"
        body = (await r.aread()).decode()
    events = sse_data(body)
    assert events[-1] == "[DONE]"
    assert "".join(e["choices"][0]["delta"].get("content") or "" for e in events[:-1] if e["choices"]) == (
        "Mock reply to: hello there"
    )


async def test_midstream_cut_is_not_replayed_and_settles_partial_usage(ladder: Harness) -> None:
    h = ladder
    h.queue("gemini", "mock-text", {"behavior": "mock-stream-cut"})
    r = await h.chat(h.keys["app"], {**HI, "stream": True})
    assert r.status_code == 200  # committed: the client already received output
    events = sse_data(r.text)
    assert "[DONE]" not in events
    assert "error" in events[-1] and events[-1]["error"]["code"] == "stream_interrupted"
    assert events[-1]["error"]["request_id"] == r.headers["x-request-id"]
    assert any(e.get("choices") and e["choices"][0]["delta"].get("content") for e in events[:-1])
    assert len(h.upstream_requests("gemini")) == 1  # no replay on the secondary
    trace = await h.trace(r.headers["x-request-id"])
    assert trace.status == "partial" and trace.error_code == "stream_interrupted"
    attempts = await h.attempts(r.headers["x-request-id"])
    assert len(attempts) == 1 and attempts[0].committed_stream and attempts[0].outcome == "partial"
    rows = await h.ledger()
    assert len(rows) == 1 and rows[0].state == "settled" and rows[0].usage_confidence == "estimated"
    assert rows[0].settled_output_tokens > 0


async def test_anthropic_midstream_failure_is_an_error_event(ladder: Harness) -> None:
    h = ladder
    h.queue("gemini", "mock-text", {"behavior": "mock-stream-cut"})
    r = await h.client.post(
        "/v1/messages",
        json={
            "model": "auto",
            "max_tokens": 64,
            "stream": True,
            "messages": [{"role": "user", "content": "hello"}],
        },
        headers={"x-api-key": h.keys["app"], "anthropic-version": "2023-06-01"},
    )
    assert r.status_code == 200
    assert "event: error" in r.text and "message_stop" not in r.text


async def test_role_only_chunk_then_failure_still_falls_back(data_dir: Path, setup_capture: Any) -> None:
    async with harness(data_dir, mock_config=MockConfig(stream_cut_after=1)) as h:
        await h.apply(ladder_doc())
        token, _ = await h.create_key("app")
        h.queue("gemini", "mock-text", {"behavior": "mock-stream-cut"})  # role chunk, then EOF
        r = await h.chat(token, {**HI, "stream": True})
        assert r.status_code == 200
        assert r.headers["x-keyladder-credential"] == "Gemini-Secondary"
        assert sse_data(r.text)[-1] == "[DONE]"


async def test_anthropic_sdk_streaming(ladder: Harness) -> None:
    h = ladder
    client = h.anthropic(h.keys["app"])
    async with client.messages.stream(
        model="auto", max_tokens=64, messages=[{"role": "user", "content": "hello"}]
    ) as stream:
        text = "".join([t async for t in stream.text_stream])
        final = await stream.get_final_message()
    assert text == "Mock reply to: hello"
    assert final.model == "mock-text" and final.usage.output_tokens > 0


async def _drive_and_disconnect(app: Any, token: str, body: dict[str, Any]) -> list[dict[str, Any]]:
    raw = json.dumps(body).encode()
    pending = [{"type": "http.request", "body": raw, "more_body": False}]
    got_body = asyncio.Event()
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        if pending:
            return pending.pop(0)
        await got_body.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)
        if message["type"] == "http.response.body" and message.get("body"):
            got_body.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/chat/completions",
        "raw_path": b"/v1/chat/completions",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"localhost"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(raw)).encode()),
            (b"authorization", f"Bearer {token}".encode()),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("localhost", 80),
    }
    await asyncio.wait_for(app(scope, receive, send), timeout=10)
    return sent


async def test_client_cancellation_closes_upstream_and_never_leaves_reserved(
    data_dir: Path, setup_capture: Any
) -> None:
    role = {
        "id": "c1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "mock-text",
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}],
    }
    word = {**role, "choices": [{"index": 0, "delta": {"content": "Hello"}, "finish_reason": None}]}
    streams: list[RecordingStream] = []

    def override(request: httpx.Request) -> httpx.Response | None:
        if request.url.host != "generativelanguage.googleapis.com":
            return None
        s = RecordingStream(
            [
                b"data: " + json.dumps(role).encode() + b"\n\n",
                b"data: " + json.dumps(word).encode() + b"\n\n",
            ],
            hang_after=True,
        )
        streams.append(s)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=s)

    async with harness(data_dir, override=override) as h:
        await h.apply(ladder_doc())
        token, _ = await h.create_key("app")
        sent = await _drive_and_disconnect(h.app, token, {**HI, "stream": True})
        await h.drain()
        assert sent[0]["type"] == "http.response.start" and sent[0]["status"] == 200
        assert any(b"Hello" in m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        assert len(streams) == 1 and streams[0].closed  # upstream connection closed
        rows = await h.ledger()
        assert len(rows) == 1
        assert rows[0].state == "uncertain"  # dispatched, no usage known: counted, never left reserved
        trace = (await h.traces())[0]
        assert trace.status == "cancelled"
        attempts = await h.attempts(trace.id)
        assert attempts[0].outcome == "cancelled"
        # The streamed time before the disconnect is upstream time, not gateway overhead.
        assert attempts[0].latency_ms is not None
        assert trace.upstream_ms == attempts[0].latency_ms
        assert trace.overhead_ms is not None and trace.total_ms == trace.upstream_ms + trace.overhead_ms
        # upstream time is whole milliseconds and can round to 0 when the client cancels right away
        assert 0 <= trace.overhead_ms <= trace.total_ms
