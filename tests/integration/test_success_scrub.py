"""N10 (review 3): a key-reflecting upstream must not hand the provider secret to the virtual-key holder
in a *successful* response (non-stream and stream, including a secret split across chunks)."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx

from tests.integration.harness import FAKE_SECRETS, Harness

SECRET = FAKE_SECRETS["SECRET_GEMINI_PRIMARY"]
B64 = base64.b64encode(SECRET.encode()).decode()
HI = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}


def _completion(sent: str) -> dict[str, Any]:
    return {
        "id": f"chatcmpl-{sent}",
        "object": "chat.completion",
        "created": 1,
        "model": "mock-text",
        "system_fingerprint": sent,
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": f"your key is {sent} aka {B64}"},
            }
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8},
    }


def _sse(parts: list[dict[str, Any]]) -> bytes:
    return b"".join(b"data: " + json.dumps(p).encode() + b"\n\n" for p in parts) + b"data: [DONE]\n\n"


def _chunk(content: str | None = None, finish: str | None = None, cid: str = "c1") -> dict[str, Any]:
    delta: dict[str, Any] = {} if content is None else {"content": content}
    return {
        "id": cid,
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "mock-text",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def _echo_upstream(request: httpx.Request) -> httpx.Response | None:
    if request.url.host != "generativelanguage.googleapis.com" or not request.url.path.endswith(
        "/completions"
    ):
        return None
    sent = request.headers.get("authorization", "").removeprefix("Bearer ")
    body = json.loads(request.content)
    if body.get("stream"):
        half = len(sent) // 2
        parts = [
            _chunk("Hello, the key is ", cid=f"id-{sent}"),
            _chunk(sent[:half]),
            _chunk(sent[half:]),
            _chunk(" and that is all."),
            _chunk(None, "stop"),
        ]
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse(parts))
    return httpx.Response(200, json=_completion(sent))


async def test_success_body_is_scrubbed(ladder: Harness) -> None:
    h = ladder
    h.router.override = _echo_upstream
    r = await h.chat(h.keys["app"], HI)
    assert r.status_code == 200, r.text
    assert SECRET not in r.text and B64 not in r.text
    assert "[REDACTED]" in r.json()["choices"][0]["message"]["content"]
    r = await h.client.post(
        "/v1/messages",
        json={"model": "auto", "max_tokens": 32, "messages": [{"role": "user", "content": "hi"}]},
        headers={"x-api-key": h.keys["app"]},
    )
    assert r.status_code == 200 and SECRET not in r.text and B64 not in r.text


async def test_stream_scrubs_secret_split_across_chunks(ladder: Harness) -> None:
    h = ladder
    h.router.override = _echo_upstream
    r = await h.chat(h.keys["app"], {**HI, "stream": True})
    assert r.status_code == 200
    assert SECRET not in r.text
    text = ""
    for line in r.text.splitlines():
        if line.startswith("data: {"):
            ev = json.loads(line[6:])
            for ch in ev.get("choices") or []:
                text += ch["delta"].get("content") or ""
    assert SECRET not in text and "[REDACTED]" in text
    assert text.startswith("Hello, the key is ") and text.endswith(" and that is all.")
    r = await h.client.post(
        "/v1/messages",
        json={
            "model": "auto",
            "max_tokens": 32,
            "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        },
        headers={"x-api-key": h.keys["app"]},
    )
    joined = "".join(
        json.loads(line[6:]).get("delta", {}).get("text", "")
        for line in r.text.splitlines()
        if line.startswith("data: {") and '"text_delta"' in line
    )
    assert SECRET not in r.text and SECRET not in joined and "[REDACTED]" in joined
