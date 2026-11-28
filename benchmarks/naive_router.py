"""Reference "naive ordered fallback" client, modelled on typical simple routers.

It tries the configured providers in order and moves to the next one on **any** error: HTTP >= 400,
a transport error, unparsable JSON, or a stream that ends without its terminator. It performs no
capability check, no free/paid check, no budget admission, and has no stream-commit rule: chunks are
forwarded to the caller as they arrive, and when a stream breaks the next provider's stream is forwarded
after them. It keeps no decision record.

This is deliberately simple; it is a baseline, not a straw man of any specific product.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import httpx


@dataclass(frozen=True)
class Provider:
    name: str
    url: str
    api_key: str
    model: str


@dataclass
class NaiveResult:
    status: int
    body: Any = None
    #: streamed content as the caller saw it (concatenated across providers for streams)
    content: str | None = None
    stream_done: bool = False
    stream_error: bool = False
    tried: list[str] = field(default_factory=list)


def _sse_data(text: str) -> list[str]:
    out = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        for line in block.split("\n"):
            if line.startswith("data:"):
                out.append(line[5:].strip())
    return out


class NaiveOrderedFallback:
    def __init__(self, http: httpx.AsyncClient, providers: list[Provider]) -> None:
        self.http = http
        self.providers = providers

    async def chat(self, body: dict[str, Any]) -> NaiveResult:
        result = NaiveResult(status=502)
        streamed: list[str] = []
        for p in self.providers:
            result.tried.append(p.name)
            try:
                resp = await self.http.post(
                    p.url, json={**body, "model": p.model}, headers={"authorization": f"Bearer {p.api_key}"}
                )
            except httpx.TransportError:
                result.status = 504
                continue
            if resp.status_code >= 400:
                result.status = resp.status_code
                try:
                    result.body = resp.json()
                except ValueError:
                    result.body = None
                continue
            if body.get("stream"):
                done = False
                for data in _sse_data(resp.text):
                    if data == "[DONE]":
                        done = True
                        break
                    try:
                        obj = json.loads(data)
                    except ValueError:
                        break
                    for choice in obj.get("choices") or []:
                        piece = (choice.get("delta") or {}).get("content")
                        if piece:
                            streamed.append(piece)  # already forwarded to the caller
                if done:
                    return NaiveResult(200, None, "".join(streamed), True, False, result.tried)
                result.stream_error = True
                continue  # replay on the next provider after partial output
            try:
                parsed = resp.json()
                if not isinstance(parsed.get("choices"), list):
                    raise ValueError("no choices")
            except (ValueError, AttributeError):
                result.status = 502
                continue
            return NaiveResult(200, parsed, None, False, False, result.tried)
        result.content = "".join(streamed) if streamed else None
        return result
