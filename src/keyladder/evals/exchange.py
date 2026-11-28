"""Client side of an evaluation: send requests to the isolated gateway and normalise what came back."""

from __future__ import annotations

import asyncio
import copy
import json
import time
from dataclasses import dataclass, field
from typing import Any

from keyladder.db.models import RequestTrace
from keyladder.evals.gateway import EvalGateway
from keyladder.evals.schema import RequestSpec, Scenario
from keyladder.evals.upstream import CURRENT_REQUEST, UpstreamCall


@dataclass
class Answer:
    """A normalised response: same fields for OpenAI/Anthropic, streamed or not."""

    shape: str
    content: str | None = None
    tool_calls: list[dict[str, str]] = field(default_factory=list)
    finish: str | None = None
    error_code: str | None = None
    stream: bool = False
    done: bool = False
    error_event: bool = False
    content_events: int = 0


@dataclass
class Exchange:
    tag: str
    status: int
    headers: dict[str, str]
    text: str
    answer: Answer
    request_id: str | None
    wall_ms: float
    calls: list[UpstreamCall] = field(default_factory=list)
    trace: dict[str, Any] | None = None

    @property
    def upstream_ms(self) -> float:
        return sum(c.duration_ms for c in self.calls)

    @property
    def served_by(self) -> str | None:
        cred = self.headers.get("x-keyladder-credential")
        model = self.headers.get("x-keyladder-model")
        if self.status != 200 or not cred or not model:
            return None
        return f"{cred}/{model}"

    @property
    def error_code(self) -> str | None:
        if self.answer.error_code:
            return self.answer.error_code
        if self.trace is not None and self.trace.get("error_code"):
            return str(self.trace["error_code"])
        return None

    def route(self) -> list[str]:
        if self.trace is None:
            return []
        return [
            f"{a['credential_name']}/{a['upstream_model']}"
            for a in self.trace["decision"].get("attempts", [])
            if a.get("outcome") not in ("egress_refused", "secret_unavailable")
        ]

    def attempt_outcomes(self) -> list[str]:
        if self.trace is None:
            return []
        out = []
        for a in self.trace["decision"].get("attempts", []):
            if a.get("outcome") in ("egress_refused", "secret_unavailable"):
                continue
            out.append(
                "success" if a.get("outcome") == "success" else str(a.get("error_class") or a["outcome"])
            )
        return out


@dataclass
class RequestRun:
    spec: RequestSpec
    body: dict[str, Any]
    exchanges: list[Exchange] = field(default_factory=list)
    simulation: dict[str, Any] | None = None


# --------------------------------------------------------------------------- parsing


def _sse_events(text: str) -> list[tuple[str | None, str]]:
    events: list[tuple[str | None, str]] = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        name: str | None = None
        data: list[str] = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].lstrip())
        if data:
            events.append((name, "\n".join(data)))
    return events


def _openai_stream(text: str) -> Answer:
    ans = Answer(shape="chat_completion", stream=True, content="")
    calls: dict[int, dict[str, str]] = {}
    for _, data in _sse_events(text):
        if data == "[DONE]":
            ans.done = True
            continue
        try:
            obj = json.loads(data)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if "error" in obj:
            ans.error_event = True
            err = obj["error"] if isinstance(obj["error"], dict) else {}
            ans.error_code = str(err.get("code") or err.get("type") or "stream_error")
            continue
        for choice in obj.get("choices") or []:
            delta = choice.get("delta") or {}
            if delta.get("content"):
                ans.content = (ans.content or "") + str(delta["content"])
                ans.content_events += 1
            for tc in delta.get("tool_calls") or []:
                slot = calls.setdefault(int(tc.get("index", 0)), {"id": "", "name": "", "arguments": ""})
                if tc.get("id"):
                    slot["id"] = str(tc["id"])
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["name"] = str(fn["name"])
                if fn.get("arguments"):
                    slot["arguments"] += str(fn["arguments"])
                ans.content_events += 1
            if choice.get("finish_reason"):
                ans.finish = str(choice["finish_reason"])
    ans.tool_calls = [calls[i] for i in sorted(calls)]
    if not ans.content:
        ans.content = None
    return ans


def _anthropic_stream(text: str) -> Answer:
    ans = Answer(shape="anthropic_message", stream=True, content="")
    blocks: dict[int, dict[str, Any]] = {}
    for name, data in _sse_events(text):
        try:
            obj = json.loads(data)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        kind = obj.get("type") or name
        if kind == "error":
            ans.error_event = True
            err = obj.get("error") if isinstance(obj.get("error"), dict) else {}
            ans.error_code = str((err or {}).get("type") or "stream_error")
        elif kind == "content_block_start":
            block = obj.get("content_block") or {}
            blocks[int(obj.get("index", 0))] = {
                "type": block.get("type"),
                "id": block.get("id", ""),
                "name": block.get("name", ""),
                "json": "",
            }
        elif kind == "content_block_delta":
            delta = obj.get("delta") or {}
            if delta.get("type") == "text_delta":
                ans.content = (ans.content or "") + str(delta.get("text", ""))
                ans.content_events += 1
            elif delta.get("type") == "input_json_delta":
                blocks.setdefault(
                    int(obj.get("index", 0)), {"type": "tool_use", "id": "", "name": "", "json": ""}
                )
                blocks[int(obj.get("index", 0))]["json"] += str(delta.get("partial_json", ""))
                ans.content_events += 1
        elif kind == "message_delta":
            stop = (obj.get("delta") or {}).get("stop_reason")
            if stop:
                ans.finish = str(stop)
        elif kind == "message_stop":
            ans.done = True
    ans.tool_calls = [
        {"id": str(b["id"]), "name": str(b["name"]), "arguments": b["json"] or "{}"}
        for _, b in sorted(blocks.items())
        if b.get("type") == "tool_use"
    ]
    if not ans.content:
        ans.content = None
    return ans


def parse_answer(endpoint: str, status: int, content_type: str, text: str) -> Answer:
    if "text/event-stream" in content_type:
        return _anthropic_stream(text) if endpoint == "messages" else _openai_stream(text)
    try:
        obj = json.loads(text)
    except ValueError:
        return Answer(shape="unknown")
    if not isinstance(obj, dict):
        return Answer(shape="unknown")
    if status >= 400 or "error" in obj:
        err = obj.get("error") if isinstance(obj.get("error"), dict) else {}
        if obj.get("type") == "error":
            return Answer(shape="error_anthropic", error_code=None)
        return Answer(shape="error_openai", error_code=str((err or {}).get("code") or "") or None)
    if endpoint == "messages":
        texts = [b.get("text", "") for b in obj.get("content") or [] if b.get("type") == "text"]
        calls = [
            {"id": str(b.get("id")), "name": str(b.get("name")), "arguments": json.dumps(b.get("input", {}))}
            for b in obj.get("content") or []
            if b.get("type") == "tool_use"
        ]
        ok = obj.get("type") == "message" and isinstance(obj.get("content"), list)
        return Answer(
            shape="anthropic_message" if ok else "unknown",
            content="".join(texts) or None,
            tool_calls=calls,
            finish=obj.get("stop_reason"),
        )
    choices = obj.get("choices")
    if obj.get("object") != "chat.completion" or not isinstance(choices, list) or not choices:
        return Answer(shape="unknown")
    msg = choices[0].get("message") or {}
    calls = [
        {
            "id": str(c.get("id")),
            "name": str((c.get("function") or {}).get("name")),
            "arguments": str((c.get("function") or {}).get("arguments")),
        }
        for c in msg.get("tool_calls") or []
    ]
    return Answer(
        shape="chat_completion",
        content=msg.get("content"),
        tool_calls=calls,
        finish=choices[0].get("finish_reason"),
    )


# --------------------------------------------------------------------------- building requests


def build_body(spec: RequestSpec, runs: dict[str, RequestRun]) -> dict[str, Any]:
    body = copy.deepcopy(spec.body)
    if spec.continue_from is None:
        return body
    prev = runs[spec.continue_from]
    if not prev.exchanges:
        return body
    ans = prev.exchanges[0].answer
    history = copy.deepcopy(prev.body.get("messages") or [])
    if spec.endpoint == "messages":
        blocks: list[dict[str, Any]] = []
        if ans.content:
            blocks.append({"type": "text", "text": ans.content})
        for call in ans.tool_calls:
            try:
                args = json.loads(call["arguments"] or "{}")
            except ValueError:
                args = {}
            blocks.append({"type": "tool_use", "id": call["id"], "name": call["name"], "input": args})
        history.append({"role": "assistant", "content": blocks})
        history.append(
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": c["id"], "content": spec.tool_result}
                    for c in ans.tool_calls
                ],
            }
        )
    else:
        history.append(
            {
                "role": "assistant",
                "content": ans.content,
                "tool_calls": [
                    {
                        "id": c["id"],
                        "type": "function",
                        "function": {"name": c["name"], "arguments": c["arguments"]},
                    }
                    for c in ans.tool_calls
                ],
            }
        )
        for c in ans.tool_calls:
            history.append({"role": "tool", "tool_call_id": c["id"], "content": spec.tool_result})
    merged = {k: v for k, v in copy.deepcopy(prev.body).items() if k != "messages"}
    merged.update({k: v for k, v in body.items() if k != "messages"})
    merged["messages"] = history + list(body.get("messages") or [])
    return merged


# --------------------------------------------------------------------------- sending


async def load_trace(gw: EvalGateway, request_id: str | None) -> dict[str, Any] | None:
    if not request_id:
        return None
    async with gw.maker() as db:
        row = await db.get(RequestTrace, request_id)
        if row is None:
            return None
        return {
            "status": row.status,
            "http_status": row.http_status,
            "error_code": row.error_code,
            "decision": row.decision or {},
            "attempts_count": row.attempts_count,
            "requirements": row.requirements,
        }


async def send(
    gw: EvalGateway, scenario: Scenario, spec: RequestSpec, body: dict[str, Any]
) -> list[Exchange]:
    path = "/v1/messages" if spec.endpoint == "messages" else "/v1/chat/completions"
    token = gw.keys[spec.key]
    if spec.auth == "invalid":
        token = "kl-0000000000-" + "x" * 43
    auth: dict[str, str] = {}
    if spec.auth != "missing":
        auth = {"x-api-key": token} if spec.endpoint == "messages" else {"authorization": f"Bearer {token}"}
    if spec.endpoint == "messages":
        auth["anthropic-version"] = "2023-06-01"
    headers = {**auth, **spec.headers}

    async def one(i: int) -> Exchange:
        tag = f"{spec.id}#{i}"
        reset = CURRENT_REQUEST.set(tag)
        try:
            t0 = time.perf_counter()
            resp = await gw.client.post(path, json=body, headers=headers)
            wall = (time.perf_counter() - t0) * 1000
        finally:
            CURRENT_REQUEST.reset(reset)
        ctype = resp.headers.get("content-type", "")
        return Exchange(
            tag=tag,
            status=resp.status_code,
            headers={k.lower(): v for k, v in resp.headers.items()},
            text=resp.text,
            answer=parse_answer(spec.endpoint, resp.status_code, ctype, resp.text),
            request_id=resp.headers.get("x-request-id"),
            wall_ms=wall,
        )

    if spec.concurrency == 1:
        exchanges = [await one(0)]
    else:
        exchanges = list(await asyncio.gather(*(one(i) for i in range(spec.concurrency))))
    await gw.drain()
    for ex in exchanges:
        ex.calls = gw.upstream.calls_for(ex.tag)
        ex.trace = await load_trace(gw, ex.request_id)
    return exchanges


async def dry_run(
    gw: EvalGateway, scenario: Scenario, spec: RequestSpec, body: dict[str, Any]
) -> dict[str, Any]:
    from keyladder.services.simulate import simulate

    return await simulate(
        gw.maker,
        now=gw.clock.now(),
        key_id=gw.key_ids[spec.key],
        project_id=None,
        model=str(body.get("model", "")),
        body=body,
        flags=None,
        overrides=None,
        request_id=f"req_eval_{scenario.id}_{spec.id}",
        health_policy=gw.app.state.gateway.health_policy,
    )
