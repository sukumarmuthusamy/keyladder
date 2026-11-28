"""End to end: reasoning deltas from reasoning models reach the client (verification review N1)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from tests.integration.conftest import ladder_doc
from tests.integration.harness import harness

HI = {"model": "auto", "messages": [{"role": "user", "content": "hello"}]}


def _sse(*objs: Any) -> bytes:
    return b"".join(b"data: " + json.dumps(o).encode() + b"\n\n" for o in objs) + b"data: [DONE]\n\n"


def _c(delta: dict[str, Any], finish: Any = None) -> dict[str, Any]:
    return {
        "id": "x",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "mock-text",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def _deltas(text: str) -> list[dict[str, Any]]:
    out = []
    for line in text.splitlines():
        if line.startswith("data: ") and line[6:] != "[DONE]":
            obj = json.loads(line[6:])
            out.extend(ch.get("delta", {}) for ch in obj.get("choices", []))
    return out


async def test_reasoning_deltas_streamed_to_client_in_order(data_dir: Path, setup_capture: Any) -> None:
    body = _sse(
        _c({"role": "assistant", "content": ""}),
        _c({"reasoning_content": "think-1"}),
        _c({"reasoning": "think-2"}),
        _c({"content": "Answer"}),
        _c({}, "stop"),
    )

    def override(req: httpx.Request) -> Any:
        if req.url.path.endswith("/chat/completions"):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)
        return None

    async with harness(data_dir, override=override) as h:
        await h.apply(ladder_doc())
        token, _ = await h.create_key("app")
        r = await h.chat(token, {**HI, "stream": True})
        assert r.status_code == 200, r.text
        deltas = _deltas(r.text)
        reasoning = [
            d.get("reasoning_content") or d.get("reasoning")
            for d in deltas
            if "reasoning_content" in d or "reasoning" in d
        ]
        assert reasoning == ["think-1", "think-2"], r.text
        first = deltas[0]
        assert (
            first.get("role") == "assistant" and first.get("reasoning_content") == "think-1"
        )  # role merged, streamed first
        assert [d.get("content") for d in deltas if d.get("content")] == ["Answer"]
