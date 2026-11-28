"""Deterministic fake LLM provider (OpenAI- and Anthropic-compatible) with scripted failure injection.

Behaviour is chosen by the requested model name (see ``BEHAVIOURS``) or by a queued scenario
(``POST /_mock/scenario``). It never contacts the network. Endpoints:

* ``POST /v1/chat/completions`` (stream and non-stream), ``GET /v1/models``, ``POST /v1/embeddings``
* ``POST /v1/messages`` (Anthropic Messages, stream and non-stream)
* ``POST /_mock/scenario`` ``{"model": "...", "steps": [{"behavior": "mock-429"} | {"status": 503,
  "json": {...}, "headers": {...}} , ...]}`` queues one-shot responses for a model (FIFO)
* ``GET /_mock/requests`` received requests (auth headers removed), ``POST /_mock/reset``

Models: ``mock-text``, ``mock-tools``, ``mock-parallel-tools``, ``mock-json``, ``mock-bad-json``,
``mock-429``, ``mock-quota``, ``mock-500``, ``mock-401``, ``mock-context``, ``mock-malformed``,
``mock-slow`` (or ``mock-slow-<ms>``), ``mock-timeout``, ``mock-stream-cut``, ``mock-fragmented``,
``mock-embed``. Tool-calling behaviours answer with text once the last message is a tool result, so
agent loops terminate.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import re
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from keyladder.protocol.anthropic_messages import (
    OpenAIToAnthropicStream,
    anthropic_to_internal,
    event_to_sse,
    internal_response_to_anthropic,
    parse_messages_request,
)
from keyladder.protocol.errors import ProtocolError
from keyladder.protocol.openai_chat import (
    AssistantMessage,
    ChatCompletion,
    ChatCompletionChunk,
    ChatCompletionRequest,
    Choice,
    ChoiceDelta,
    ChunkChoice,
    NamedToolChoice,
    ResponseFormatJSONObject,
    ResponseFormatJSONSchema,
    ResponseFunctionCall,
    ResponseMessage,
    ResponseToolCall,
    TextPart,
    ToolCallDelta,
    ToolCallFunctionDelta,
    ToolMessage,
    Usage,
    UserMessage,
    content_text,
    dump_chunk,
    dump_completion,
    iter_message_parts,
    parse_chat_request,
)
from keyladder.protocol.sse import DONE_BYTES, encode_json

BEHAVIOURS = (
    "mock-text",
    "mock-tools",
    "mock-parallel-tools",
    "mock-json",
    "mock-bad-json",
    "mock-429",
    "mock-quota",
    "mock-500",
    "mock-401",
    "mock-context",
    "mock-malformed",
    "mock-slow",
    "mock-timeout",
    "mock-stream-cut",
    "mock-fragmented",
    "mock-embed",
)
_SLOW = re.compile(r"^mock-slow-(\d{1,6})$")
_B62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
MOCK_CREATED = 1_764_000_000  # fixed timestamp for deterministic output


@dataclass
class MockConfig:
    slow_ms: int = 300
    timeout_ms: int = 120_000
    stream_cut_after: int = 2
    fragment_size: int = 3
    retry_after_s: int = 7
    #: if set, the Bearer token / x-api-key must equal this value.
    api_key: str | None = None
    max_recorded: int = 1000
    #: if set, ``/_mock/*`` control endpoints require ``X-Mock-Control-Token: <value>`` (recommended
    #: whenever the mock listens on anything but loopback).
    control_token: str | None = None


@dataclass
class ScenarioStep:
    behavior: str | None = None
    status: int | None = None
    json_body: Any = None
    headers: dict[str, str] = field(default_factory=dict)
    delay_ms: int = 0


@dataclass
class MockState:
    requests: deque[dict[str, Any]] = field(default_factory=deque)
    scenarios: dict[str, deque[ScenarioStep]] = field(default_factory=dict)
    seq: int = 0


# --------------------------------------------------------------------------------------------------------
# Deterministic helpers
# --------------------------------------------------------------------------------------------------------


def mock_token_count(text: str) -> int:
    """Deterministic 'tokenizer': ceil(chars / 4), at least 1 for non-empty text."""
    return max(1, math.ceil(len(text) / 4)) if text else 0


def _digest(*parts: str) -> bytes:
    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode("utf-8"))
        h.update(b"\x00")
    return h.digest()


def _b62(data: bytes, n: int) -> str:
    num = int.from_bytes(data, "big")
    out = []
    for _ in range(n):
        num, r = divmod(num, 62)
        out.append(_B62[r])
    return "".join(out)


def tool_call_id(seed: str, index: int, *, style: str = "openai") -> str:
    d = _digest(seed, str(index), style)
    return f"toolu_01{_b62(d, 22)}" if style == "anthropic" else f"call_{_b62(d, 24)}"


def sample_from_schema(schema: Any, depth: int = 0) -> Any:
    """A deterministic value that satisfies simple JSON schemas (types, enum, const, required)."""
    if depth > 8 or not isinstance(schema, dict):
        return None
    if "const" in schema:
        return schema["const"]
    if isinstance(schema.get("enum"), list) and schema["enum"]:
        return schema["enum"][0]
    if "default" in schema:
        return schema["default"]
    for key in ("anyOf", "oneOf", "allOf"):
        if isinstance(schema.get(key), list) and schema[key]:
            return sample_from_schema(schema[key][0], depth + 1)
    typ = schema.get("type")
    if isinstance(typ, list):
        typ = next((t for t in typ if t != "null"), "null")
    if typ == "object" or (typ is None and "properties" in schema):
        props = schema.get("properties") or {}
        return {k: sample_from_schema(v, depth + 1) for k, v in props.items() if isinstance(v, dict)}
    if typ == "array":
        item = sample_from_schema(schema.get("items", {}), depth + 1)
        try:
            n = min(max(1, int(schema.get("minItems", 1))), 16)  # bounded: hostile schemas cannot OOM
        except (TypeError, ValueError, OverflowError):
            n = 1
        return [item for _ in range(n)]
    if typ == "string":
        fmt = schema.get("format")
        if fmt == "date":
            return "2026-01-01"
        if fmt == "date-time":
            return "2026-01-01T00:00:00Z"
        return "example"
    if typ == "integer":
        return int(schema.get("minimum", 1))
    if typ == "number":
        return float(schema.get("minimum", 1.5))
    if typ == "boolean":
        return True
    return None


def _prompt_tokens(req: ChatCompletionRequest) -> int:
    total = 0
    for m in req.messages:
        total += 3
        for p in iter_message_parts(m):
            total += mock_token_count(p.text) if isinstance(p, TextPart) else 85
        if isinstance(m, AssistantMessage):
            for c in m.tool_calls or []:
                total += mock_token_count(c.function.arguments) + 3
    for t in req.tools or []:
        total += mock_token_count(json.dumps(t.model_dump(mode="json", exclude_none=True)))
    return total + 3


def _last_user_text(req: ChatCompletionRequest) -> str:
    for m in reversed(req.messages):
        if isinstance(m, UserMessage):
            return content_text(m.content, sep=" ")
    return ""


# --------------------------------------------------------------------------------------------------------
# Behaviour -> internal completion
# --------------------------------------------------------------------------------------------------------


@dataclass
class _Outcome:
    content: str | None
    tool_calls: list[tuple[str, str, str]]  # (id, name, arguments)
    finish: str


def _plan_completion(behavior: str, req: ChatCompletionRequest, seed: str, id_style: str) -> _Outcome:
    last_is_tool = isinstance(req.messages[-1], ToolMessage)
    tools = req.tools if req.tool_choice != "none" else None
    if behavior in ("mock-tools", "mock-parallel-tools", "mock-fragmented") and tools and not last_is_tool:
        chosen = tools
        if isinstance(req.tool_choice, NamedToolChoice):
            name = req.tool_choice.function.name
            chosen = [t for t in tools if t.function.name == name] or tools
        n = 2 if behavior == "mock-parallel-tools" and req.parallel_tool_calls is not False else 1
        picks = [chosen[i % len(chosen)] for i in range(n)]
        calls = [
            (
                tool_call_id(seed, i, style=id_style),
                t.function.name,
                json.dumps(
                    sample_from_schema(t.function.parameters or {"type": "object"}) or {},
                    separators=(",", ":"),
                ),
            )
            for i, t in enumerate(picks)
        ]
        return _Outcome(None, calls, "tool_calls")
    if last_is_tool:
        last = req.messages[-1]
        text = f"Tool result received: {content_text(last.content)[:200]}"
    elif behavior == "mock-json":
        rf = req.response_format
        if isinstance(rf, ResponseFormatJSONSchema):
            value = sample_from_schema(rf.json_schema.schema_ or {"type": "object"})
        else:
            value = {"result": "ok", "echo": _last_user_text(req)[:60]}
        text = json.dumps(value, separators=(",", ":"))
    elif behavior == "mock-bad-json":
        text = '{"result": "ok", "items": [1, 2'
    else:
        prompt = _last_user_text(req)
        text = f"Mock reply to: {prompt[:200]}" if prompt else "Mock reply."
        if isinstance(req.response_format, ResponseFormatJSONObject):
            text = json.dumps({"text": text})
    finish = "stop"
    limit = req.effective_max_output()
    if limit is not None and mock_token_count(text) > limit:
        text = text[: limit * 4]
        finish = "length"
    return _Outcome(text, [], finish)


def _completion(req: ChatCompletionRequest, out: _Outcome, seed: str) -> ChatCompletion:
    completion_text = (out.content or "") + "".join(a for _, _, a in out.tool_calls)
    prompt = _prompt_tokens(req)
    comp = mock_token_count(completion_text) + 3 * len(out.tool_calls)
    return ChatCompletion(
        id=f"chatcmpl-mock{_b62(_digest(seed, 'id'), 20)}",
        created=MOCK_CREATED,
        model=req.model,
        choices=[
            Choice(
                index=0,
                message=ResponseMessage(
                    content=out.content,
                    tool_calls=[
                        ResponseToolCall(id=i, function=ResponseFunctionCall(name=n, arguments=a))
                        for i, n, a in out.tool_calls
                    ]
                    or None,
                ),
                finish_reason=out.finish,
            )
        ],
        usage=Usage(prompt_tokens=prompt, completion_tokens=comp, total_tokens=prompt + comp),
    )


def _split(text: str, parts: int) -> list[str]:
    if not text:
        return []
    size = max(1, math.ceil(len(text) / parts))
    return [text[i : i + size] for i in range(0, len(text), size)]


def _chunks(resp: ChatCompletion, *, include_usage: bool) -> list[ChatCompletionChunk]:
    choice = resp.choices[0]
    msg = choice.message

    def mk(delta: ChoiceDelta, finish: str | None = None) -> ChatCompletionChunk:
        return ChatCompletionChunk(
            id=resp.id,
            created=resp.created,
            model=resp.model,
            choices=[ChunkChoice(index=0, delta=delta, finish_reason=finish)],
        )

    out = [mk(ChoiceDelta(role="assistant", content=""))]
    for piece in _split(msg.content or "", 3):
        out.append(mk(ChoiceDelta(content=piece)))
    for idx, call in enumerate(msg.tool_calls or []):
        out.append(
            mk(
                ChoiceDelta(
                    tool_calls=[
                        ToolCallDelta(
                            index=idx,
                            id=call.id,
                            type="function",
                            function=ToolCallFunctionDelta(name=call.function.name, arguments=""),
                        )
                    ]
                )
            )
        )
        for frag in _split(call.function.arguments, 3):
            out.append(
                mk(
                    ChoiceDelta(
                        tool_calls=[ToolCallDelta(index=idx, function=ToolCallFunctionDelta(arguments=frag))]
                    )
                )
            )
    out.append(mk(ChoiceDelta(), choice.finish_reason))
    if include_usage:
        out.append(
            ChatCompletionChunk(
                id=resp.id, created=resp.created, model=resp.model, choices=[], usage=resp.usage
            )
        )
    return out


# --------------------------------------------------------------------------------------------------------
# Error bodies
# --------------------------------------------------------------------------------------------------------


def _openai_error(behavior: str, cfg: MockConfig) -> tuple[int, dict[str, Any], dict[str, str]]:
    if behavior == "mock-429":
        return (
            429,
            {
                "error": {
                    "message": "Rate limit reached for requests per minute. "
                    f"Please try again in {cfg.retry_after_s}s.",
                    "type": "requests",
                    "code": "rate_limit_exceeded",
                }
            },
            {
                "retry-after": str(cfg.retry_after_s),
                "x-ratelimit-limit-requests": "60",
                "x-ratelimit-remaining-requests": "0",
                "x-ratelimit-reset-requests": f"{cfg.retry_after_s}s",
            },
        )
    if behavior == "mock-quota":
        return (
            429,
            {
                "error": {
                    "message": "You exceeded your current quota, please check your plan and billing details.",
                    "type": "insufficient_quota",
                    "code": "insufficient_quota",
                }
            },
            {},
        )
    if behavior == "mock-500":
        return (
            500,
            {
                "error": {
                    "message": "The server had an error while processing your request.",
                    "type": "server_error",
                }
            },
            {},
        )
    if behavior == "mock-401":
        return (
            401,
            {
                "error": {
                    "message": "Incorrect API key provided.",
                    "type": "invalid_request_error",
                    "code": "invalid_api_key",
                }
            },
            {},
        )
    # mock-context
    return (
        400,
        {
            "error": {
                "message": (
                    "This model's maximum context length is 32768 tokens. "
                    "However, your messages resulted in 99999 tokens."
                ),
                "type": "invalid_request_error",
                "param": "messages",
                "code": "context_length_exceeded",
            }
        },
        {},
    )


def _anthropic_error(behavior: str, cfg: MockConfig) -> tuple[int, dict[str, Any], dict[str, str]]:
    def env(t: str, m: str) -> dict[str, Any]:
        return {"type": "error", "error": {"type": t, "message": m}, "request_id": "req_mock"}

    if behavior == "mock-429":
        return (
            429,
            env("rate_limit_error", "Number of requests has exceeded your rate limit."),
            {"retry-after": str(cfg.retry_after_s)},
        )
    if behavior == "mock-quota":
        return (
            400,
            env("invalid_request_error", "Your credit balance is too low to access the Anthropic API."),
            {},
        )
    if behavior == "mock-500":
        return 529, env("overloaded_error", "Overloaded"), {}
    if behavior == "mock-401":
        return 401, env("authentication_error", "invalid x-api-key"), {}
    return 400, env("invalid_request_error", "prompt is too long: 99999 tokens > 32768 maximum"), {}


_ERROR_BEHAVIOURS = frozenset({"mock-429", "mock-quota", "mock-500", "mock-401", "mock-context"})


# --------------------------------------------------------------------------------------------------------
# App
# --------------------------------------------------------------------------------------------------------


_SENSITIVE_HEADER = re.compile(r"(?i)(authorization|cookie|api[-_]?key|token|secret|password|-key$)")


def _sensitive_header(name: str) -> bool:
    """Headers never recorded by ``/_mock/requests`` (any credential-looking name)."""
    return bool(_SENSITIVE_HEADER.search(name))


def create_app(config: MockConfig | None = None) -> FastAPI:
    cfg = config or MockConfig()
    state = MockState()
    app = FastAPI(title="Keyladder mock upstream", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.mock_state = state
    app.state.mock_config = cfg

    def record(request: Request, body: Any) -> None:
        headers = {k: v for k, v in request.headers.items() if not _sensitive_header(k)}
        state.requests.append(
            {
                "method": request.method,
                "path": request.url.path,
                "model": body.get("model") if isinstance(body, dict) else None,
                "headers": headers,
                "body": body,
            }
        )
        while len(state.requests) > cfg.max_recorded:
            state.requests.popleft()

    def authorized(request: Request) -> bool:
        token = request.headers.get("x-api-key")
        auth = request.headers.get("authorization", "")
        if token is None and auth.lower().startswith("bearer "):
            token = auth[7:].strip()
        if not token:
            return False
        return cfg.api_key is None or token == cfg.api_key

    def resolve(model: str) -> tuple[str | None, ScenarioStep | None, int]:
        q = state.scenarios.get(model)
        step = q.popleft() if q else None
        delay = 0
        behavior: str | None
        if step is not None:
            delay = step.delay_ms
            behavior = step.behavior if step.status is None else None
            if step.behavior is None and step.status is None:
                behavior = model
        else:
            behavior = model
        if behavior is not None:
            m = _SLOW.match(behavior)
            if m:
                delay += int(m.group(1))
                behavior = "mock-slow"
            elif behavior == "mock-slow":
                delay += cfg.slow_ms
            elif behavior == "mock-timeout":
                delay += cfg.timeout_ms
            if behavior not in BEHAVIOURS:
                behavior = "unknown"
        return behavior, step, delay

    async def read_json(request: Request) -> Any:
        raw = await request.body()
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            return None

    def seed_for(body: Any) -> str:
        state.seq += 1
        return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest() + str(
            state.seq
        )

    # ---------------------------------------------------------------- OpenAI chat completions

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> Response:
        body = await read_json(request)
        record(request, body)
        if not authorized(request):
            return JSONResponse(
                {
                    "error": {
                        "message": "Missing or invalid API key.",
                        "type": "invalid_request_error",
                        "code": "invalid_api_key",
                    }
                },
                status_code=401,
            )
        try:
            req = parse_chat_request(body)
        except ProtocolError as exc:
            return JSONResponse(
                {
                    "error": {
                        "message": exc.message,
                        "type": "invalid_request_error",
                        "param": exc.param,
                        "code": exc.code,
                    }
                },
                status_code=exc.http_status,
            )
        behavior, step, delay = resolve(req.model)
        if delay:
            await asyncio.sleep(delay / 1000)
        if step is not None and step.status is not None:
            return JSONResponse(step.json_body, status_code=step.status, headers=step.headers)
        if behavior == "unknown":
            return JSONResponse(
                {
                    "error": {
                        "message": f"The model `{req.model}` does not exist.",
                        "type": "invalid_request_error",
                        "code": "model_not_found",
                    }
                },
                status_code=404,
            )
        if behavior in _ERROR_BEHAVIOURS:
            status, err, headers = _openai_error(behavior, cfg)
            return JSONResponse(err, status_code=status, headers=headers)
        assert behavior is not None
        seed = seed_for(body)
        rl_headers = {"x-ratelimit-limit-requests": "1000", "x-ratelimit-remaining-requests": "999"}
        if behavior == "mock-malformed" and not req.stream:
            return Response(
                b'{"id": "x", "choices": "not-a-list"', media_type="application/json", headers=rl_headers
            )
        resp = _completion(req, _plan_completion(behavior, req, seed, "openai"), seed)
        if not req.stream:
            return JSONResponse(dump_completion(resp), headers=rl_headers)
        chunks = _chunks(resp, include_usage=req.wants_stream_usage)

        async def gen() -> AsyncIterator[bytes]:
            if behavior == "mock-malformed":
                yield encode_json(dump_chunk(chunks[0]))
                yield b"data: {not json\n\n"
                return
            limit = cfg.stream_cut_after if behavior == "mock-stream-cut" else None
            payload = bytearray()
            for i, c in enumerate(chunks):
                if limit is not None and i >= limit:
                    return  # connection ends without finish_reason / [DONE]
                data = encode_json(dump_chunk(c))
                if behavior == "mock-fragmented":
                    payload.extend(data)
                else:
                    yield data
                    await asyncio.sleep(0)
            if behavior == "mock-fragmented":
                payload.extend(b": keepalive\r\n\r\n")
                payload.extend(DONE_BYTES)
                size = max(1, cfg.fragment_size)
                for j in range(0, len(payload), size):
                    yield bytes(payload[j : j + size])
                return
            yield DONE_BYTES

        return StreamingResponse(gen(), media_type="text/event-stream", headers=rl_headers)

    # ---------------------------------------------------------------- Anthropic messages

    @app.post("/v1/messages")
    async def messages(request: Request) -> Response:
        body = await read_json(request)
        record(request, body)
        if not authorized(request):
            return JSONResponse(
                {"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}},
                status_code=401,
            )
        try:
            areq = parse_messages_request(body)
            req, _ = anthropic_to_internal(areq)
        except ProtocolError as exc:
            return JSONResponse(
                {"type": "error", "error": {"type": "invalid_request_error", "message": exc.message}},
                status_code=400,
            )
        behavior, step, delay = resolve(req.model)
        if delay:
            await asyncio.sleep(delay / 1000)
        if step is not None and step.status is not None:
            return JSONResponse(step.json_body, status_code=step.status, headers=step.headers)
        if behavior == "unknown":
            return JSONResponse(
                {"type": "error", "error": {"type": "not_found_error", "message": f"model: {req.model}"}},
                status_code=404,
            )
        if behavior in _ERROR_BEHAVIOURS:
            status, err, headers = _anthropic_error(behavior, cfg)
            return JSONResponse(err, status_code=status, headers=headers)
        assert behavior is not None
        seed = seed_for(body)
        if behavior == "mock-malformed" and not req.stream:
            return Response(b'{"type": "message", "content": 5', media_type="application/json")
        resp = _completion(req, _plan_completion(behavior, req, seed, "anthropic"), seed)
        msg_id = f"msg_01{_b62(_digest(seed, 'msg'), 22)}"
        if not req.stream:
            out = internal_response_to_anthropic(resp, model=req.model)
            out = out.model_copy(update={"id": msg_id})
            return JSONResponse(out.model_dump(mode="json", exclude_none=True))
        tr = OpenAIToAnthropicStream(
            model=req.model, message_id=msg_id, input_tokens=resp.usage.prompt_tokens if resp.usage else 0
        )
        chunks = _chunks(resp, include_usage=True)

        async def agen() -> AsyncIterator[bytes]:
            payload = bytearray()
            limit = cfg.stream_cut_after if behavior == "mock-stream-cut" else None
            emitted = 0
            pinged = False
            for c in chunks:
                for ev in tr.feed(c):
                    if limit is not None and emitted >= limit:
                        return
                    data = event_to_sse(ev)
                    emitted += 1
                    if behavior == "mock-fragmented":
                        payload.extend(data)
                    else:
                        yield data
                if emitted >= 1 and not pinged:
                    pinged = True
                    ping = b'event: ping\ndata: {"type":"ping"}\n\n'
                    if behavior == "mock-fragmented":
                        payload.extend(ping)
                    else:
                        yield ping
            if behavior == "mock-malformed":
                yield b"event: content_block_delta\ndata: {broken\n\n"
                return
            for ev in tr.finish(usage=resp.usage):
                if limit is not None and emitted >= limit:
                    return
                data = event_to_sse(ev)
                emitted += 1
                if behavior == "mock-fragmented":
                    payload.extend(data)
                else:
                    yield data
            if behavior == "mock-fragmented":
                size = max(1, cfg.fragment_size)
                for j in range(0, len(payload), size):
                    yield bytes(payload[j : j + size])

        return StreamingResponse(agen(), media_type="text/event-stream")

    # ---------------------------------------------------------------- models / embeddings

    @app.get("/v1/models")
    async def models(request: Request) -> Response:
        record(request, None)
        if not authorized(request):
            if request.headers.get("anthropic-version"):
                return JSONResponse(
                    {
                        "type": "error",
                        "error": {"type": "authentication_error", "message": "invalid x-api-key"},
                    },
                    status_code=401,
                )
            return JSONResponse(
                {
                    "error": {
                        "message": "Missing API key.",
                        "type": "invalid_request_error",
                        "code": "invalid_api_key",
                    }
                },
                status_code=401,
            )
        if request.headers.get("anthropic-version"):
            data = [
                {"type": "model", "id": m, "display_name": m, "created_at": "2026-01-01T00:00:00Z"}
                for m in BEHAVIOURS
            ]
            return JSONResponse(
                {"data": data, "has_more": False, "first_id": data[0]["id"], "last_id": data[-1]["id"]}
            )
        return JSONResponse(
            {
                "object": "list",
                "data": [
                    {"id": m, "object": "model", "created": MOCK_CREATED, "owned_by": "keyladder-mock"}
                    for m in BEHAVIOURS
                ],
            }
        )

    @app.post("/v1/embeddings")
    async def embeddings(request: Request) -> Response:
        body = await read_json(request)
        record(request, body)
        if not authorized(request):
            return JSONResponse(
                {"error": {"message": "Missing API key.", "type": "invalid_request_error"}}, status_code=401
            )
        if not isinstance(body, dict) or "input" not in body or not isinstance(body.get("model"), str):
            return JSONResponse(
                {"error": {"message": "model and input are required", "type": "invalid_request_error"}},
                status_code=400,
            )
        inputs = body["input"]
        items = (
            [inputs]
            if isinstance(inputs, str) or (isinstance(inputs, list) and inputs and isinstance(inputs[0], int))
            else inputs
        )
        if not isinstance(items, list) or not items:
            return JSONResponse(
                {"error": {"message": "input must be non-empty", "type": "invalid_request_error"}},
                status_code=400,
            )
        dims = body.get("dimensions") or 8
        data = []
        tokens = 0
        for i, item in enumerate(items):
            text = item if isinstance(item, str) else json.dumps(item)
            tokens += mock_token_count(text)
            d = _digest(text, str(dims))
            vec = [round((d[j % len(d)] / 127.5) - 1.0, 6) for j in range(int(dims))]
            data.append({"object": "embedding", "index": i, "embedding": vec})
        return JSONResponse(
            {
                "object": "list",
                "data": data,
                "model": body["model"],
                "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
            }
        )

    # ---------------------------------------------------------------- control API

    def control_denied(request: Request) -> Response | None:
        if cfg.control_token is None:
            return None
        supplied = request.headers.get("x-mock-control-token", "")
        if not hmac.compare_digest(supplied.encode(), cfg.control_token.encode()):
            return JSONResponse({"error": "control token required"}, status_code=401)
        return None

    @app.post("/_mock/scenario")
    async def scenario(request: Request) -> Response:
        if (denied := control_denied(request)) is not None:
            return denied
        body = await read_json(request)
        if (
            not isinstance(body, dict)
            or not isinstance(body.get("model"), str)
            or not isinstance(body.get("steps"), list)
        ):
            return JSONResponse({"error": "expected {model: str, steps: [...]}"}, status_code=400)
        q = state.scenarios.setdefault(body["model"], deque())
        for raw in body["steps"]:
            if not isinstance(raw, dict):
                return JSONResponse({"error": "each step must be an object"}, status_code=400)
            behavior = raw.get("behavior")
            if behavior is not None and behavior not in BEHAVIOURS and not _SLOW.match(str(behavior)):
                return JSONResponse({"error": f"unknown behavior {behavior!r}"}, status_code=400)
            status = raw.get("status")
            delay = raw.get("delay_ms") or 0
            hdrs = raw.get("headers") or {}
            if (
                (status is not None and not (isinstance(status, int) and 100 <= status <= 599))
                or not isinstance(delay, int)
                or not 0 <= delay <= 600_000
                or not isinstance(hdrs, dict)
            ):
                return JSONResponse(
                    {"error": "invalid status, delay_ms (0-600000) or headers"}, status_code=400
                )
            q.append(
                ScenarioStep(
                    behavior=behavior,
                    status=status,
                    json_body=raw.get("json"),
                    headers={str(k): str(v) for k, v in hdrs.items()},
                    delay_ms=delay,
                )
            )
        return JSONResponse({"queued": len(q)})

    @app.get("/_mock/requests")
    async def recorded(request: Request) -> Response:
        if (denied := control_denied(request)) is not None:
            return denied
        return JSONResponse({"requests": list(state.requests)})

    @app.post("/_mock/reset")
    async def reset(request: Request) -> Response:
        if (denied := control_denied(request)) is not None:
            return denied
        state.requests.clear()
        state.scenarios.clear()
        state.seq = 0
        return JSONResponse({"ok": True})

    return app


def run(host: str = "127.0.0.1", port: int = 8790, config: MockConfig | None = None) -> None:
    """Serve the mock upstream with uvicorn (blocking)."""
    import uvicorn

    uvicorn.run(create_app(config), host=host, port=port, log_level="warning")
