"""Defined behaviour for streams that are already running when the kill switch is engaged or the key is
revoked (docs/api.md "In-flight requests and streams"):

* a request that was admitted before the change runs to completion: an already-started stream keeps
  streaming to ``[DONE]``, is settled normally and its trace is ``success``;
* every request that arrives after the change is refused (503 ``kill_switch_active`` / 401
  ``invalid_api_key``), including a second request with the same key while the first is still streaming.

Both checks are made at admission (start of the request), not per chunk. This test pins that contract.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx

from tests.integration.conftest import ladder_doc
from tests.integration.harness import harness

HI = {"model": "auto", "messages": [{"role": "user", "content": "hello there"}]}


def _chunk(delta: dict[str, Any], finish: str | None = None, usage: dict[str, int] | None = None) -> bytes:
    body: dict[str, Any] = {
        "id": "c1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "mock-text",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    if usage is not None:
        body["usage"] = usage
    return b"data: " + json.dumps(body).encode() + b"\n\n"


class GatedStream(httpx.AsyncByteStream):
    """Sends the first words, then waits for ``gate`` before finishing the stream normally."""

    def __init__(self, gate: asyncio.Event) -> None:
        self.gate = gate
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield _chunk({"role": "assistant", "content": ""})
        yield _chunk({"content": "Hello"})
        await self.gate.wait()
        yield _chunk({"content": " world"})
        yield _chunk({}, "stop", {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5})
        yield b"data: [DONE]\n\n"

    async def aclose(self) -> None:
        self.closed = True


async def _stream_in_background(
    app: Any, token: str, first_output: asyncio.Event
) -> tuple[asyncio.Task[None], list[dict[str, Any]]]:
    """Drive one streaming request through the ASGI app without disconnecting; ``first_output`` is set once
    the client has received a content chunk."""
    raw = json.dumps({**HI, "stream": True}).encode()
    pending = [{"type": "http.request", "body": raw, "more_body": False}]
    never = asyncio.Event()
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        if pending:
            return pending.pop(0)
        await never.wait()  # the client stays connected
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)
        if message["type"] == "http.response.body" and b"Hello" in message.get("body", b""):
            first_output.set()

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
        "client": ("127.0.0.1", 50001),
        "server": ("localhost", 80),
    }
    return asyncio.create_task(app(scope, receive, send)), sent


def _body(sent: list[dict[str, Any]]) -> str:
    return b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode()


async def _run(data_dir: Path, change: str) -> None:
    gate = asyncio.Event()
    streams: list[GatedStream] = []

    def override(request: httpx.Request) -> httpx.Response | None:
        if request.url.host != "generativelanguage.googleapis.com":
            return None
        stream = GatedStream(gate)
        streams.append(stream)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

    async with harness(data_dir, override=override) as h:
        await h.apply(ladder_doc())
        token, key_id = await h.create_key("app")
        admin = await h.admin()
        first_output = asyncio.Event()
        task, sent = await _stream_in_background(h.app, token, first_output)
        await asyncio.wait_for(first_output.wait(), timeout=10)

        if change == "kill_switch":
            r = await admin.patch("/admin/api/settings", json={"values": {"kill_switch": True}})
            assert r.status_code == 200, r.text
            refused = await h.chat(token, HI)
            assert refused.status_code == 503
            assert refused.json()["error"]["code"] == "kill_switch_active"
        else:
            r = await admin.post(f"/admin/api/keys/{key_id}/revoke")
            assert r.status_code == 200, r.text
            refused = await h.chat(token, HI)
            assert refused.status_code == 401
            assert refused.json()["error"]["code"] == "invalid_api_key"
        assert len(streams) == 1  # the refused request never reached a provider

        # The stream that was already running finishes normally.
        gate.set()
        await asyncio.wait_for(task, timeout=10)
        await h.drain()
        assert sent[0]["type"] == "http.response.start" and sent[0]["status"] == 200
        body = _body(sent)
        assert "Hello" in body and " world" in body and body.rstrip().endswith("data: [DONE]")
        assert '"error"' not in body
        traces = {t.status for t in await h.traces()}
        assert "success" in traces
        rows = await h.ledger()
        assert len(rows) == 1 and rows[0].state == "settled"
        assert rows[0].settled_output_tokens == 2


async def test_kill_switch_lets_running_streams_finish_and_refuses_new_requests(
    data_dir: Path, setup_capture: Any
) -> None:
    await _run(data_dir, "kill_switch")


async def test_key_revocation_lets_running_streams_finish_and_refuses_new_requests(
    data_dir: Path, setup_capture: Any
) -> None:
    await _run(data_dir, "revoke")
