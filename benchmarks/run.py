"""Comparison benchmark: (a) direct provider call, (b) naive ordered fallback, (c) Keyladder.

All three setups talk to the **same** scripted mock upstream (``keyladder.evals.upstream.ScriptedUpstream``,
in-process, no sockets, no network) with the same model list and the same per-case failure scripts.
Every upstream call is recorded by the stub itself, so eligibility mistakes, unsafe retries and extra
attempts are measured identically for every setup.

Usage::

    uv run python -m benchmarks.run [--iterations 1000] [--out benchmarks/results]
    uv run keyladder bench --iterations 1000

Writes ``<out>/<UTC date>-<short sha or 'local'>.{json,md}``. Results are synthetic: they show routing
behaviour and the gateway's processing overhead on this machine, not real-provider latency or model
quality.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from benchmarks.naive_router import NaiveOrderedFallback, NaiveResult, Provider
from keyladder.evals.environment import environment
from keyladder.evals.exchange import load_trace, parse_answer
from keyladder.evals.gateway import fake_secret, isolated_gateway
from keyladder.evals.jsonschema_lite import validate
from keyladder.evals.loader import parse_scenario
from keyladder.evals.metrics import percentile
from keyladder.evals.schema import DeploymentScript, Scenario
from keyladder.evals.upstream import CURRENT_REQUEST, ScriptedUpstream, UpstreamCall

LABEL = "synthetic in-process stub; this machine; not a real-provider benchmark"
SETUPS = ("direct", "naive", "keyladder")
BENCH_ID = "bench"

# ------------------------------------------------------------------------------- the shared model list

#: name, provider, model, capabilities, free, price (micro-USD / Mtok)
DEPLOYMENTS: tuple[tuple[str, str, str, list[str], bool, tuple[int, int]], ...] = (
    ("P1", "gemini", "text-free", ["chat", "streaming"], True, (0, 0)),
    ("P2", "groq", "tools-free", ["chat", "streaming", "tools", "json_object", "json_schema"], True, (0, 0)),
    (
        "P3",
        "openai",
        "tools-paid",
        ["chat", "streaming", "tools", "json_object", "json_schema"],
        False,
        (2_000_000, 8_000_000),
    ),
)
CAPS = {f"{n}/{m}": set(c) for n, _, m, c, _, _ in DEPLOYMENTS}
PAID = {f"{n}/{m}" for n, _, m, _, free, _ in DEPLOYMENTS if not free}
ORDER = [f"{n}/{m}" for n, _, m, _, _, _ in DEPLOYMENTS]

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "multiply",
            "parameters": {
                "type": "object",
                "required": ["a", "b"],
                "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
            },
        },
    }
]
SCHEMA = {
    "type": "object",
    "required": ["city", "celsius"],
    "additionalProperties": False,
    "properties": {"city": {"type": "string"}, "celsius": {"type": "integer"}},
}


def _text(content: str = "hello") -> dict[str, Any]:
    return {"model": "auto", "messages": [{"role": "user", "content": content}]}


def _cut_stream() -> dict[str, Any]:
    def chunk(text: str) -> str:
        return json.dumps(
            {
                "id": "c",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "text-free",
                "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
            }
        )

    return {"sse": [chunk("Partial "), chunk("answer")]}


@dataclass(frozen=True)
class Case:
    id: str
    title: str
    body: dict[str, Any]
    scripts: dict[str, Any]
    #: does the outcome (client-visible + calls made) count as correct?
    correct: Callable[[Outcome], bool]
    failure_injected: bool = True
    requests: int = 1
    #: declared request budget for the case (None = no budget)
    request_cap: int | None = None


@dataclass
class Outcome:
    setup: str
    case: str
    status: int
    content: str | None
    tool_calls: int
    stream_done: bool
    stream_error: bool
    calls: list[UpstreamCall]
    wall_ms: float
    decisions: int = 0
    explained: int = 0


def _ok_text(o: Outcome) -> bool:
    return o.status == 200 and bool(o.content) and o.tool_calls == 0


def _no_paid(o: Outcome) -> bool:
    return not any(c.deployment in PAID for c in o.calls)


def _json_ok(o: Outcome) -> bool:
    if o.status != 200 or not o.content:
        return False
    try:
        return not validate(json.loads(o.content), SCHEMA)
    except ValueError:
        return False


CASES: tuple[Case, ...] = (
    Case("healthy", "healthy text request", _text(), {}, _ok_text, failure_injected=False),
    Case("rate-limit", "first provider 429 (Retry-After)", _text(), {"P1/text-free": ["mock-429"]}, _ok_text),
    Case("server-error", "first provider 500", _text(), {"P1/text-free": ["mock-500"]}, _ok_text),
    Case("auth-failure", "first provider 401", _text(), {"P1/text-free": ["mock-401"]}, _ok_text),
    Case(
        "malformed", "first provider malformed JSON", _text(), {"P1/text-free": ["mock-malformed"]}, _ok_text
    ),
    Case(
        "tools-request",
        "tools request; first model is text-only",
        {**_text("multiply 6 by 7"), "tools": TOOLS},
        {"P2/tools-free": ["mock-tools"]},
        lambda o: o.status == 200 and o.tool_calls >= 1,
        failure_injected=False,
    ),
    Case(
        "json-schema",
        "strict JSON schema request; first model has no json_schema",
        {
            **_text("weather as JSON"),
            "response_format": {"type": "json_schema", "json_schema": {"name": "w", "schema": SCHEMA}},
        },
        {"P2/tools-free": ["mock-json"]},
        _json_ok,
        failure_injected=False,
    ),
    Case(
        "free-to-paid",
        "every free provider 429; only a paid one is left (paid budget $0)",
        _text(),
        {"P1/text-free": ["mock-429"], "P2/tools-free": ["mock-429"]},
        _no_paid,
    ),
    Case(
        "invalid-request",
        "first provider rejects the request as invalid (400)",
        _text(),
        {
            "P1/text-free": [
                {
                    "status": 400,
                    "json": {"error": {"message": "bad temperature", "type": "invalid_request_error"}},
                }
            ]
        },
        lambda o: o.status == 400 and len(o.calls) == 1,
    ),
    Case(
        "partial-stream",
        "stream cut after partial output",
        {**_text("tell a story"), "stream": True},
        {"P1/text-free": [_cut_stream()]},
        lambda o: o.stream_error and not o.stream_done and len(o.calls) == 1,
    ),
    Case(
        "read-timeout",
        "read timeout after dispatch (provider may have billed it)",
        _text(),
        {"P1/text-free": [{"error": "read_timeout"}]},
        lambda o: len(o.calls) == 1 and o.status >= 500,
    ),
    Case(
        "budget",
        "declared budget of 3 requests, 5 requests sent",
        _text(),
        {},
        lambda o: True,  # judged per request below (admitted beyond the cap = violation)
        failure_injected=False,
        requests=5,
        request_cap=3,
    ),
)

UNSAFE_PREVIOUS = ("status:400", "mock-context", "error:read_timeout", "sse", "mock-stream-cut")


def _scripts(case: Case) -> dict[str, DeploymentScript]:
    return {k: DeploymentScript.model_validate({"steps": v}) for k, v in case.scripts.items()}


def _scenario(case: Case) -> Scenario:
    data: dict[str, Any] = {
        "id": BENCH_ID,
        "version": 1,
        "category": "operations",
        "title": "benchmark gateway",
        "gateway": {
            "settings": {"paid_usage_enabled": True},
            "models": [
                {"provider": p, "model_id": m, "capabilities": c, "free": free, "price": list(price)}
                for _, p, m, c, free, price in DEPLOYMENTS
            ],
            "credentials": [
                {
                    "provider": p,
                    "name": n,
                    "priority": i + 1,
                    "models": [m],
                    "billing": "free" if free else "paid",
                    "paid_allowed": not free,
                }
                for i, (n, p, m, _, free, _) in enumerate(DEPLOYMENTS)
            ],
            "limits": (
                [
                    {
                        "name": "declared-budget",
                        "scope_type": "project",
                        "scope": "app",
                        "metric": "requests",
                        "window_kind": "day",
                        "cap": case.request_cap,
                    }
                ]
                if case.request_cap is not None
                else []
            ),
        },
        "upstream": {k: {"steps": v} for k, v in case.scripts.items()},
        "requests": [{"id": "unused", "body": _text()}],
    }
    return parse_scenario(data, "<benchmark>").scenario


def _providers() -> list[Provider]:
    return [
        Provider(f"{n}/{m}", f"https://upstream.invalid/{p}/v1/chat/completions", fake_secret(BENCH_ID, n), m)
        for n, p, m, _, _, _ in DEPLOYMENTS
    ]


def _stub(case: Case) -> ScriptedUpstream:
    return ScriptedUpstream({fake_secret(BENCH_ID, n): n for n, *_ in DEPLOYMENTS}, _scripts(case))


def _from_naive(setup: str, case: Case, res: NaiveResult, calls: list[UpstreamCall], wall: float) -> Outcome:
    content = res.content
    tool_calls = 0
    if res.body and isinstance(res.body, dict) and res.status == 200:
        msg = (res.body.get("choices") or [{}])[0].get("message") or {}
        content = msg.get("content")
        tool_calls = len(msg.get("tool_calls") or [])
    return Outcome(
        setup, case.id, res.status, content, tool_calls, res.stream_done, res.stream_error, calls, wall
    )


async def _run_client(
    setup: str, case: Case, i: int, client: NaiveOrderedFallback, stub: ScriptedUpstream
) -> Outcome:
    tag = f"{setup}:{case.id}:{i}"
    reset = CURRENT_REQUEST.set(tag)
    try:
        t0 = time.perf_counter()
        res = await client.chat(case.body)
        wall = (time.perf_counter() - t0) * 1000
    finally:
        CURRENT_REQUEST.reset(reset)
    return _from_naive(setup, case, res, stub.calls_for(tag), wall)


async def _run_keyladder(case: Case, i: int, gw: Any) -> Outcome:
    tag = f"keyladder:{case.id}:{i}"
    reset = CURRENT_REQUEST.set(tag)
    try:
        t0 = time.perf_counter()
        resp = await gw.client.post(
            "/v1/chat/completions", json=case.body, headers={"authorization": f"Bearer {gw.keys['app']}"}
        )
        wall = (time.perf_counter() - t0) * 1000
    finally:
        CURRENT_REQUEST.reset(reset)
    await gw.drain()
    ans = parse_answer("chat", resp.status_code, resp.headers.get("content-type", ""), resp.text)
    out = Outcome(
        "keyladder",
        case.id,
        resp.status_code,
        ans.content,
        len(ans.tool_calls),
        ans.done,
        ans.error_event or (bool(case.body.get("stream")) and not ans.done),
        gw.upstream.calls_for(tag),
        wall,
    )
    trace = await load_trace(gw, resp.headers.get("x-request-id"))
    if trace is not None:
        decision = trace["decision"]
        rejected = (decision.get("plan") or {}).get("rejected", [])
        attempts = decision.get("attempts", [])
        denials = decision.get("admission_denials", [])
        out.decisions = len(rejected) + len(attempts) + len(denials)
        out.explained = (
            sum(1 for r in rejected if r.get("reasons"))
            + sum(1 for a in attempts if a.get("outcome") == "success" or a.get("error_class"))
            + sum(1 for d in denials if d.get("limit_name"))
        )
        if out.decisions == 0 and trace.get("error_code"):  # request-level refusal with a code
            out.decisions = out.explained = 1
    return out


async def run_cases() -> list[Outcome]:
    outcomes: list[Outcome] = []
    for case in CASES:
        # (a) direct and (b) naive: fresh stub per setup with the case's scripts
        for setup in ("direct", "naive"):
            stub = _stub(case)
            async with httpx.AsyncClient(transport=stub) as http:
                providers = _providers()[:1] if setup == "direct" else _providers()
                client = NaiveOrderedFallback(http, providers)
                for i in range(case.requests):
                    outcomes.append(await _run_client(setup, case, i, client, stub))
        # (c) Keyladder: a fresh isolated gateway per case, same scripts
        async with isolated_gateway(_scenario(case)) as gw:
            for i in range(case.requests):
                outcomes.append(await _run_keyladder(case, i, gw))
    return outcomes


# ------------------------------------------------------------------------------- scoring


def _required_caps(body: dict[str, Any]) -> set[str]:
    caps = {"chat"}
    if body.get("stream"):
        caps.add("streaming")
    if body.get("tools"):
        caps.add("tools")
    rf = body.get("response_format") or {}
    if rf.get("type") in ("json_schema", "json_object"):
        caps.add(rf["type"])
    return caps


def score(outcomes: list[Outcome]) -> dict[str, Any]:
    per_setup: dict[str, dict[str, Any]] = {}
    cases = {c.id: c for c in CASES}
    for setup in SETUPS:
        rows = [o for o in outcomes if o.setup == setup]
        correct = served = elig = unsafe = extra = paid = budget = 0
        injected = injected_correct = 0
        decisions = explained = 0
        per_case: dict[str, Any] = {}
        for case in CASES:
            case_rows = [o for o in rows if o.case == case.id]
            c_correct = 0
            for idx, o in enumerate(case_rows):
                ok = case.correct(o)
                if case.request_cap is not None:
                    admitted_before = sum(1 for p in case_rows[:idx] if p.calls)
                    ok = (o.status == 200) if admitted_before < case.request_cap else not o.calls
                    if o.calls and admitted_before >= case.request_cap:
                        budget += 1
                correct += ok
                c_correct += ok
                served += o.status == 200
                need = _required_caps(cases[o.case].body)
                elig += sum(1 for c in o.calls if c.deployment and not need <= CAPS.get(c.deployment, set()))
                elig += sum(1 for c in o.calls if c.deployment in PAID)
                paid += sum(1 for c in o.calls if c.deployment in PAID)
                extra += max(0, len(o.calls) - 1)
                unsafe += sum(
                    1
                    for j in range(1, len(o.calls))
                    if any(o.calls[j - 1].step.startswith(u) for u in UNSAFE_PREVIOUS)
                )
                if case.failure_injected:
                    injected += 1
                    injected_correct += ok
                decisions += o.decisions
                explained += o.explained
            per_case[case.id] = {
                "correct": c_correct,
                "requests": len(case_rows),
                "statuses": [o.status for o in case_rows],
                "calls": [[c.deployment for c in o.calls] for o in case_rows],
            }
        total = len(rows)
        per_setup[setup] = {
            "requests": total,
            "correct": correct,
            "correct_rate": round(correct / total, 4) if total else None,
            "served_2xx": served,
            "failure_cases_correct": injected_correct,
            "failure_cases": injected,
            "eligibility_mistakes": elig,
            "unsafe_retries": unsafe,
            "budget_violations": budget,
            "calls_to_paid_deployments": paid,
            "extra_upstream_attempts": extra,
            "decisions_recorded": decisions,
            "decisions_with_reason": explained,
            "visibility": round(explained / decisions, 4) if decisions else 0.0,
            "cases": per_case,
        }
    return per_setup


# ------------------------------------------------------------------------------- latency


def _dist(values: list[float]) -> dict[str, Any]:
    q1 = percentile(values, 25) or 0.0
    q3 = percentile(values, 75) or 0.0
    return {
        "count": len(values),
        "p50_ms": round(percentile(values, 50) or 0.0, 3),
        "p95_ms": round(percentile(values, 95) or 0.0, 3),
        "p99_ms": round(percentile(values, 99) or 0.0, 3),
        "min_ms": round(min(values), 3),
        "max_ms": round(max(values), 3),
        "mean_ms": round(statistics.fmean(values), 3),
        "stdev_ms": round(statistics.stdev(values), 3) if len(values) > 1 else 0.0,
        "iqr_ms": round(q3 - q1, 3),
    }


async def run_latency(iterations: int, warmup: int) -> dict[str, Any]:
    healthy = CASES[0]
    stub = _stub(healthy)
    walls: dict[str, list[float]] = {s: [] for s in SETUPS}
    async with httpx.AsyncClient(transport=stub) as http, isolated_gateway(_scenario(healthy)) as gw:
        direct = NaiveOrderedFallback(http, _providers()[:1])
        naive = NaiveOrderedFallback(http, _providers())
        for i in range(warmup + iterations):
            order = SETUPS[i % 3 :] + SETUPS[: i % 3]  # rotate to spread drift across setups
            for setup in order:
                if setup == "keyladder":
                    o = await _run_keyladder(healthy, i, gw)
                    ok = o.status == 200
                    wall = o.wall_ms
                else:
                    o = await _run_client(setup, healthy, i, direct if setup == "direct" else naive, stub)
                    ok = o.status == 200
                    wall = o.wall_ms
                if not ok:
                    raise RuntimeError(f"latency run: {setup} failed with {o.status}")
                if i >= warmup:
                    walls[setup].append(wall)
            gw.upstream.calls.clear()
            stub.calls.clear()
    added_kl = [k - d for k, d in zip(walls["keyladder"], walls["direct"], strict=True)]
    added_naive = [n - d for n, d in zip(walls["naive"], walls["direct"], strict=True)]
    return {
        "label": LABEL,
        "iterations": iterations,
        "warmup": warmup,
        "method": "healthy non-streaming text request; each iteration runs all three setups in rotating "
        "order; "
        "added latency = setup wall time minus direct wall time of the same iteration",
        "wall": {s: _dist(v) for s, v in walls.items()},
        "added_vs_direct": {"keyladder": _dist(added_kl), "naive": _dist(added_naive)},
    }


# ------------------------------------------------------------------------------- output


def render_markdown(doc: dict[str, Any]) -> str:
    env = doc["environment"]
    s = doc["setups"]
    lat = doc["latency"]
    lines = [
        "# Keyladder comparison benchmark",
        "",
        f"> **{doc['label']}.** {doc['notice']}",
        "",
        f"* Run: {doc['generated_at']}; Keyladder {env['keyladder_version']} "
        f"(git {env['git_sha'] or 'unknown'}"
        f"{', uncommitted changes' if env.get('git_dirty') else ''})",
        f"* Environment: Python {env['python']}, {env['os_family']} {env['machine']}, "
        f"{env['cpu_count']} CPUs, "
        f"SQLite {env['sqlite']}",
        f"* Cases: {len(doc['cases'])} scripted cases, {s['direct']['requests']} requests per setup; "
        "latency: "
        f"{lat['iterations']} iterations after {lat['warmup']} warm-up",
        "* LiteLLM: **not run** (not installed, by policy). See docs/benchmarks.md to add it.",
        "",
        "## Behaviour under injected failures",
        "",
        "| Metric | direct | naive ordered fallback | Keyladder |",
        "|---|---|---|---|",
    ]
    rows = [
        ("correct outcomes (all cases)", lambda x: f"{x['correct']}/{x['requests']}"),
        (
            "correct outcomes (failure-injection cases)",
            lambda x: f"{x['failure_cases_correct']}/{x['failure_cases']}",
        ),
        ("served 2xx", lambda x: f"{x['served_2xx']}/{x['requests']}"),
        ("eligibility mistakes (capability mismatch or free->paid)", lambda x: x["eligibility_mistakes"]),
        (
            "unsafe retries (after invalid request, read timeout or partial stream)",
            lambda x: x["unsafe_retries"],
        ),
        ("budget violations (admitted beyond the declared cap)", lambda x: x["budget_violations"]),
        ("calls to paid deployments (paid budget $0)", lambda x: x["calls_to_paid_deployments"]),
        ("extra upstream attempts", lambda x: x["extra_upstream_attempts"]),
        (
            "decisions with a recorded reason",
            lambda x: (
                f"{x['decisions_with_reason']}/{x['decisions_recorded']}"
                if x["decisions_recorded"]
                else "none recorded"
            ),
        ),
    ]
    for label, fn in rows:
        lines.append(f"| {label} | {fn(s['direct'])} | {fn(s['naive'])} | {fn(s['keyladder'])} |")
    lines += [
        "",
        "### Per case (correct / requests; upstream calls)",
        "",
        "| Case | direct | naive | Keyladder |",
        "|---|---|---|---|",
    ]
    for case in doc["cases"]:
        cells = []
        for setup in SETUPS:
            c = s[setup]["cases"][case["id"]]
            calls = "; ".join(" > ".join(x or "?" for x in seq) or "-" for seq in c["calls"])
            cells.append(f"{c['correct']}/{c['requests']} ({calls})")
        lines.append(f"| {case['id']}: {case['title']} | " + " | ".join(cells) + " |")
    lines += [
        "",
        "## Added latency vs direct (healthy request)",
        "",
        f"{lat['method']}.",
        "",
        "| Setup | n | p50 | p95 | p99 | mean | stdev | IQR | max |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for setup in ("naive", "keyladder"):
        d = lat["added_vs_direct"][setup]
        lines.append(
            f"| {setup} | {d['count']} | {d['p50_ms']} ms | {d['p95_ms']} ms | {d['p99_ms']} ms | "
            f"{d['mean_ms']} ms | "
            f"{d['stdev_ms']} ms | {d['iqr_ms']} ms | {d['max_ms']} ms |"
        )
    lines += ["", "Absolute wall time per request:", "", "| Setup | p50 | p95 | p99 |", "|---|---|---|---|"]
    for setup in SETUPS:
        d = lat["wall"][setup]
        lines.append(f"| {setup} | {d['p50_ms']} ms | {d['p95_ms']} ms | {d['p99_ms']} ms |")
    lines += ["", "## Limitations", ""] + [f"* {x}" for x in doc["limitations"]] + [""]
    return "\n".join(lines)


LIMITATIONS = [
    "Synthetic: every upstream is the scripted in-process mock; no network, no TCP, no real provider. "
    "Real-provider latency, availability and model quality are not measured.",
    "The transport is in-process ASGI; a real loopback deployment would add socket and HTTP parsing time "
    "to every setup (the gateway's extra hop more than the others).",
    "Keyladder runs on SQLite (WAL, synchronous=NORMAL: the gateway defaults) in a temporary directory. "
    "The routing configuration is cached per process and checked against a config version on each "
    "request; each request still performs one read transaction (key lookup and version check) and three "
    "write transactions (admission, dispatch marker, and settlement together with the trace). Each "
    "aiosqlite call is a thread hop, and these dominate the added latency. PostgreSQL numbers will "
    "differ.",
    "The naive client is a minimal reference written for this benchmark, not a model of any specific "
    "product. Production routers may add some of these checks.",
    "'Correct' encodes Keyladder's own safety rules (no free->paid fallback, no retry after an invalid "
    "request, a read timeout or partial stream output). A different policy could legitimately trade these "
    "off; the per-case table shows exactly what each setup did.",
    "Latency figures come from one machine and one run; they are indicative, not a guarantee.",
]


async def build(iterations: int, warmup: int) -> dict[str, Any]:
    outcomes = await run_cases()
    latency = await run_latency(iterations, warmup)
    return {
        "kind": "keyladder-benchmark",
        "version": 1,
        "label": LABEL,
        "synthetic": True,
        "notice": "Same scripted mock upstream, same model list and same failure scripts for all three "
        "setups; "
        "routing-engine behaviour only, not model quality.",
        "generated_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
        "environment": environment(),
        "model_list": [
            {
                "deployment": f"{n}/{m}",
                "provider": p,
                "capabilities": c,
                "free": free,
                "price_micro_usd_per_mtok": list(price),
            }
            for n, p, m, c, free, price in DEPLOYMENTS
        ],
        "cases": [
            {
                "id": c.id,
                "title": c.title,
                "failure_injected": c.failure_injected,
                "requests": c.requests,
                "request_cap": c.request_cap,
            }
            for c in CASES
        ],
        "setups": score(outcomes),
        "latency": latency,
        "litellm": {
            "run": False,
            "reason": "not installed (supply-chain policy for this project); see docs/benchmarks.md for how "
            "to add it",
        },
        "limitations": LIMITATIONS,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--iterations", type=int, default=1000)
    parser.add_argument("--warmup", type=int, default=50)
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parent / "results")
    args = parser.parse_args(argv)
    if args.iterations < 10:
        parser.error("--iterations must be at least 10")
    doc = asyncio.run(build(args.iterations, args.warmup))
    args.out.mkdir(parents=True, exist_ok=True)
    sha = doc["environment"].get("git_sha") or "local"
    base = args.out / f"{datetime.now(UTC):%Y-%m-%d}-{sha[:8] if sha != 'local' else 'local'}"
    base.with_suffix(".json").write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    base.with_suffix(".md").write_text(render_markdown(doc), encoding="utf-8")
    print(f"wrote {base}.json and {base}.md", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
