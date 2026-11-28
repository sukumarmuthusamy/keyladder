"""Minimal Keyladder provider plugin: echoes the last user message. Makes no network calls."""

from __future__ import annotations

import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Mapping
from typing import Self

import httpx

from keyladder.protocol.openai_chat import (
    ChatCompletion,
    ChatCompletionChunk,
    Choice,
    ChoiceDelta,
    ChunkChoice,
    ResponseMessage,
    UserMessage,
    content_text,
)
from keyladder.providers.base import (
    AdapterRequest,
    AdapterResult,
    CredentialCheck,
    ProviderProfile,
    RateLimitInfo,
    StreamSummary,
    UpstreamModelInfo,
    UsageConfidence,
    UsageReport,
)


def _reply(req: AdapterRequest) -> str:
    for m in reversed(req.request.messages):
        if isinstance(m, UserMessage):
            return "echo: " + content_text(m.content, sep=" ")
    return "echo:"


def _usage(text: str) -> UsageReport:
    out = max(1, len(text) // 4)
    return UsageReport(1, out, 1 + out, UsageConfidence.ESTIMATED)


class _EchoStream:
    def __init__(self, req: AdapterRequest) -> None:
        self._req = req
        self._pending: deque[ChatCompletionChunk] = deque()
        self.summary: StreamSummary | None = None
        self.rate_limit: RateLimitInfo | None = None
        self.adjustments: tuple[str, ...] = ()

    async def __aenter__(self) -> Self:
        text = _reply(self._req)
        cid = f"chatcmpl-{uuid.uuid4().hex}"
        for delta, finish in ((ChoiceDelta(role="assistant", content=text), None), (ChoiceDelta(), "stop")):
            self._pending.append(
                ChatCompletionChunk(
                    id=cid,
                    model=self._req.upstream_model,
                    choices=[ChunkChoice(index=0, delta=delta, finish_reason=finish)],
                )
            )
        self.summary = StreamSummary(_usage(text), "stop", None, 0.0, 0.0, len(self._pending))
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def __aiter__(self) -> AsyncIterator[ChatCompletionChunk]:
        return self._gen()

    async def _gen(self) -> AsyncIterator[ChatCompletionChunk]:
        while self._pending:
            yield self._pending.popleft()

    async def aclose(self) -> None:
        self._pending.clear()


class EchoAdapter:
    """Plugin adapter. Keyladder calls ``EchoAdapter(profile, client)``."""

    def __init__(self, profile: ProviderProfile, client: httpx.AsyncClient) -> None:
        self.profile = profile
        self._client = client  # unused: this example never touches the network

    async def chat(self, req: AdapterRequest) -> AdapterResult:
        t0 = time.monotonic()
        text = _reply(req)
        resp = ChatCompletion(
            model=req.upstream_model,
            choices=[Choice(index=0, message=ResponseMessage(content=text), finish_reason="stop")],
        )
        return AdapterResult(resp, _usage(text), None, (time.monotonic() - t0) * 1000, 200)

    def chat_stream(self, req: AdapterRequest) -> _EchoStream:
        return _EchoStream(req)

    async def list_models(
        self, *, secret: str | None, base_url: str, extra_headers: Mapping[str, str] | None = None
    ) -> list[UpstreamModelInfo]:
        return [UpstreamModelInfo(id="echo-1", owned_by="example")]

    async def check_credential(
        self, *, secret: str | None, base_url: str, extra_headers: Mapping[str, str] | None = None
    ) -> CredentialCheck:
        return CredentialCheck(ok=True, model_count=1)
