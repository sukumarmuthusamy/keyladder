"""Builders shared by data-plane tests."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import Any

import httpx

from keyladder.catalog.capabilities import Capability, CapabilityState
from keyladder.catalog.pricing import Pricing
from keyladder.protocol.openai_chat import ChatCompletionRequest, parse_chat_request
from keyladder.providers.base import AdapterRequest, AuthScheme, ProfileQuirks, ProviderProfile
from keyladder.routing.snapshot import CredentialSnap, DeploymentSnap, HealthSnap, ModelSnap

NOW = datetime(2026, 11, 26, 12, 0, 0, tzinfo=UTC)

D = CapabilityState.DOCUMENTED
U = CapabilityState.UNKNOWN
X = CapabilityState.UNSUPPORTED
V = CapabilityState.VERIFIED

ALL_DOCUMENTED = {c: D for c in Capability if c is not Capability.EMBEDDINGS}


def chat_req(**kw: Any) -> ChatCompletionRequest:
    body: dict[str, Any] = {"model": "m", "messages": [{"role": "user", "content": "hello"}]}
    body.update(kw)
    return parse_chat_request(body)


def profile(slug: str = "testp", **quirks: Any) -> ProviderProfile:
    auth = quirks.pop("auth", AuthScheme())
    return ProviderProfile(
        slug=slug,
        display_name=slug,
        adapter_type="openai_compat",
        base_url="https://upstream.test/v1",
        auth=auth,
        quirks=ProfileQuirks(**quirks),
    )


def areq(req: ChatCompletionRequest | None = None, **kw: Any) -> AdapterRequest:
    return AdapterRequest(
        request=req or chat_req(),
        upstream_model=kw.pop("upstream_model", "up-model"),
        secret=kw.pop("secret", "sk-testsecret1234567890"),
        base_url=kw.pop("base_url", "https://upstream.test/v1"),
        **kw,
    )


def sse_body(*objs: Any, done: bool = True) -> bytes:
    out = b"".join(b"data: " + json.dumps(o).encode() + b"\n\n" for o in objs)
    return out + (b"data: [DONE]\n\n" if done else b"")


def chunk(
    content: str | None = None,
    *,
    finish: str | None = None,
    tool_calls: Any = None,
    usage: Any = None,
    choices: bool = True,
) -> dict[str, Any]:
    delta: dict[str, Any] = {}
    if content is not None:
        delta["content"] = content
    if tool_calls is not None:
        delta["tool_calls"] = tool_calls
    c: dict[str, Any] = {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "up-model",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}] if choices else [],
    }
    if usage is not None:
        c["usage"] = usage
    return c


class RecordingStream(httpx.AsyncByteStream):
    """Byte stream that records whether it was closed (to prove cancellation closes upstream)."""

    def __init__(self, parts: Iterable[bytes], *, hang_after: bool = False) -> None:
        self.parts = list(parts)
        self.closed = False
        self.yielded = 0
        self.hang_after = hang_after

    async def __aiter__(self):  # type: ignore[no-untyped-def,override]
        import asyncio

        for p in self.parts:
            self.yielded += 1
            yield p
        if self.hang_after:
            await asyncio.sleep(3600)

    async def aclose(self) -> None:
        self.closed = True


def transport(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def cred(cid: str, provider: str, *, priority: int = 10, **kw: Any) -> CredentialSnap:
    return CredentialSnap(id=cid, provider_slug=provider, name=kw.pop("name", cid), priority=priority, **kw)


def model(
    mid: str,
    provider: str,
    *,
    model_id: str | None = None,
    caps: dict[Capability, CapabilityState] | None = None,
    free: bool | None = True,
    pricing: Pricing | None = None,
    **kw: Any,
) -> ModelSnap:
    return ModelSnap(
        id=mid,
        provider_slug=provider,
        model_id=model_id or mid,
        capabilities=caps if caps is not None else dict(ALL_DOCUMENTED),
        free_tier=free,
        pricing=pricing,
        context_window=kw.pop("context_window", 128_000),
        max_output_tokens=kw.pop("max_output_tokens", 8192),
        **kw,
    )


def dep(
    c: CredentialSnap, m: ModelSnap, *, rank: int = 0, health: HealthSnap | None = None
) -> DeploymentSnap:
    return DeploymentSnap(credential=c, model=m, rank_within_credential=rank, health=health or HealthSnap())
