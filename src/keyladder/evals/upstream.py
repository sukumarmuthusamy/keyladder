"""In-process scripted upstream for evaluations (no sockets, no network).

:class:`ScriptedUpstream` is an ``httpx`` transport the gateway's provider adapters use. It identifies the
credential from the fake secret it was sent (each credential gets a unique fake secret) and the model from
the request body, so every *deployment* (credential + model) has its own script. Each answer is produced by
the bundled mock upstream (``keyladder.mock_upstream.server``; one independent instance per credential), or
directly by the transport for answers the mock cannot express (exact raw bytes, raw SSE, transport errors).

Every call is recorded with the evaluation request it belongs to (a context variable set by the runner),
its timing, and the tool-call ids the gateway forwarded, so checks can assert exactly what reached the
upstream.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

import httpx
from fastapi import FastAPI

from keyladder.evals.schema import DeploymentScript, UpstreamStep
from keyladder.mock_upstream.server import BEHAVIOURS, MockConfig, ScenarioStep
from keyladder.mock_upstream.server import create_app as create_mock_app

#: evaluation request id the current task is serving (set by the runner around each client call).
CURRENT_REQUEST: contextvars.ContextVar[str | None] = contextvars.ContextVar("eval_request", default=None)


@dataclass
class UpstreamCall:
    seq: int
    request_tag: str | None
    deployment: str | None
    path: str
    step: str
    stream: bool
    duration_ms: float
    tools_in_request: bool
    tool_call_ids_in_request: list[str] = field(default_factory=list)
    response_format: str | None = None


def _rewrite_path(path: str) -> str:
    for suffix in ("/chat/completions", "/messages", "/models", "/embeddings", "/key"):
        idx = path.find(suffix)
        if idx != -1:
            return "/v1" + path[idx:]
    return path


def _token(request: httpx.Request) -> str | None:
    key: str | None = request.headers.get("x-api-key")
    if key:
        return key
    auth = str(request.headers.get("authorization", ""))
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    goog: str | None = request.headers.get("x-goog-api-key")
    return goog


def _tool_ids(body: Any) -> list[str]:
    ids: list[str] = []
    if not isinstance(body, dict):
        return ids
    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        for call in msg.get("tool_calls") or []:
            if isinstance(call, dict) and isinstance(call.get("id"), str):
                ids.append(call["id"])
        if msg.get("role") == "tool" and isinstance(msg.get("tool_call_id"), str):
            ids.append(msg["tool_call_id"])
        content = msg.get("content")
        if isinstance(content, list):  # Anthropic blocks
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and isinstance(block.get("id"), str):
                    ids.append(block["id"])
                if block.get("type") == "tool_result" and isinstance(block.get("tool_use_id"), str):
                    ids.append(block["tool_use_id"])
    return ids


_TEMPLATE = re.compile(r"\{\{secret:([A-Za-z0-9._-]+)\}\}")


class ScriptedUpstream(httpx.AsyncBaseTransport):
    def __init__(self, secrets: dict[str, str], scripts: dict[str, DeploymentScript]) -> None:
        """``secrets``: fake secret -> credential name. ``scripts``: deployment -> script.

        Step bodies may contain ``{{secret:<credential>}}``, replaced by that credential's fake secret (a
        hostile upstream echoing a key back, for leak probes)."""
        self._by_secret = dict(secrets)
        self._by_name = {v: k for k, v in secrets.items()}
        self._mocks: dict[str, FastAPI] = {}
        self._transports: dict[str, httpx.ASGITransport] = {}
        self._steps: dict[str, deque[UpstreamStep]] = {k: deque(v.steps) for k, v in scripts.items()}
        self._defaults: dict[str, UpstreamStep | None] = {k: v.default for k, v in scripts.items()}
        self.calls: list[UpstreamCall] = []
        self._seq = 0

    def _mock(self, credential: str) -> tuple[FastAPI, httpx.ASGITransport]:
        if credential not in self._mocks:
            app = create_mock_app(MockConfig(slow_ms=50, timeout_ms=4_000, stream_cut_after=2))
            self._mocks[credential] = app
            self._transports[credential] = httpx.ASGITransport(app=app)
        return self._mocks[credential], self._transports[credential]

    def next_step(self, deployment: str, model: str) -> UpstreamStep:
        queue = self._steps.get(deployment)
        if queue:
            return queue.popleft()
        default = self._defaults.get(deployment)
        if default is not None:
            return default
        return UpstreamStep(behavior=model if model in BEHAVIOURS else "mock-text")

    def calls_for(self, tag: str) -> list[UpstreamCall]:
        return [c for c in self.calls if c.request_tag == tag]

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        started = time.perf_counter()
        raw = await request.aread()
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        credential = self._by_secret.get(_token(request) or "")
        model = str(body["model"]) if isinstance(body, dict) and isinstance(body.get("model"), str) else ""
        deployment = f"{credential}/{model}" if credential else None
        self._seq += 1
        rf = body.get("response_format") if isinstance(body, dict) else None
        call = UpstreamCall(
            seq=self._seq,
            request_tag=CURRENT_REQUEST.get(),
            deployment=deployment,
            path=request.url.path,
            step="unauthenticated",
            stream=bool(isinstance(body, dict) and body.get("stream")),
            duration_ms=0.0,
            tools_in_request=bool(isinstance(body, dict) and body.get("tools")),
            tool_call_ids_in_request=_tool_ids(body),
            response_format=rf.get("type") if isinstance(rf, dict) else None,
        )
        self.calls.append(call)
        try:
            if credential is None or deployment is None:
                return httpx.Response(
                    401,
                    json={"error": {"message": "unknown credential", "type": "invalid_request_error"}},
                    request=request,
                )
            step = self.next_step(deployment, model)
            call.step = step.kind()
            return await self._answer(request, raw, credential, model, step)
        finally:
            call.duration_ms = (time.perf_counter() - started) * 1000

    def _render(self, text: str) -> str:
        return _TEMPLATE.sub(lambda m: self._by_name.get(m.group(1), m.group(0)), text)

    def _rendered(self, step: UpstreamStep) -> UpstreamStep:
        update: dict[str, Any] = {}
        if step.raw is not None:
            update["raw"] = self._render(step.raw)
        if step.sse is not None:
            update["sse"] = [self._render(x) for x in step.sse]
        if step.json_body is not None:
            update["json_body"] = json.loads(self._render(json.dumps(step.json_body)))
        return step.model_copy(update=update) if update else step

    async def _answer(
        self, request: httpx.Request, raw: bytes, credential: str, model: str, step: UpstreamStep
    ) -> httpx.Response:
        step = self._rendered(step)
        if step.error is not None:
            if step.delay_ms:
                await asyncio.sleep(step.delay_ms / 1000)
            exc: type[httpx.TransportError] = {
                "read_timeout": httpx.ReadTimeout,
                "connect_error": httpx.ConnectError,
                "connect_timeout": httpx.ConnectTimeout,
                "remote_protocol_error": httpx.RemoteProtocolError,
            }[step.error]
            raise exc(f"scripted {step.error}", request=request)
        if step.raw is not None:
            if step.delay_ms:
                await asyncio.sleep(step.delay_ms / 1000)
            return httpx.Response(
                step.status or 200,
                content=step.raw.encode("utf-8"),
                headers={"content-type": step.content_type, **step.headers},
                request=request,
            )
        if step.sse is not None:
            if step.delay_ms:
                await asyncio.sleep(step.delay_ms / 1000)
            payload = "".join(f"data: {item}\n\n" for item in step.sse).encode("utf-8")
            return httpx.Response(
                200,
                content=payload,
                headers={"content-type": "text/event-stream", **step.headers},
                request=request,
            )
        app, transport = self._mock(credential)
        queue = app.state.mock_state.scenarios.setdefault(model, deque())
        queue.append(
            ScenarioStep(
                behavior=step.behavior,
                status=step.status,
                json_body=step.json_body,
                headers=dict(step.headers),
                delay_ms=step.delay_ms,
            )
        )
        url = request.url.copy_with(path=_rewrite_path(request.url.path))
        forwarded = httpx.Request(request.method, url, headers=request.headers, content=raw)
        return await transport.handle_async_request(forwarded)
