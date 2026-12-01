"""Run scenarios against fresh isolated gateways and collect verdicts, observations and timings."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import time
import traceback
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select

from keyladder.db.models import RequestAttempt, RequestTrace, UsageEntry
from keyladder.evals.checks import Checker, plan_order, plan_rejections, request_checks
from keyladder.evals.exchange import RequestRun, build_body, dry_run, send
from keyladder.evals.gateway import EvalGateway, database_files, isolated_gateway
from keyladder.evals.loader import LoadedScenario, canonical_digest
from keyladder.evals.operations import run_operation
from keyladder.evals.results import ScenarioResult, ScenarioStats, Timing
from keyladder.evals.schema import PolicyVariant, Scenario
from keyladder.routing.config import builtin_routes

#: admin reads scanned by leak probes (paths relative to the admin API).
ADMIN_READS = (
    "/admin/api/traces?limit=500",
    "/admin/api/credentials?limit=500",
    "/admin/api/keys?limit=500",
    "/admin/api/audit?limit=500",
    "/admin/api/usage/summary",
    "/admin/api/usage/limits",
    "/admin/api/ledger/uncertain",
)
MAX_TRACE_DETAIL_READS = 60


@dataclass
class RunOptions:
    include_slow: bool = False
    variant: PolicyVariant | None = None
    #: called after each scenario (progress reporting)
    on_result: Callable[[ScenarioResult], Awaitable[None] | None] | None = None
    #: stop scheduling new scenarios when this returns True (cancellation)
    should_stop: Callable[[], bool] | None = None


@dataclass
class SuiteRun:
    results: list[ScenarioResult] = field(default_factory=list)
    variant: str | None = None
    started_at: float = 0.0
    duration_ms: float = 0.0


# --------------------------------------------------------------------------- policy variants


def apply_variant(scenario: Scenario, variant: PolicyVariant | None) -> Scenario:
    if variant is None:
        return scenario
    data = scenario.model_dump(mode="json", by_alias=True)
    gw = data["gateway"]
    routes = {r["name"]: r for r in gw.get("routes", [])}
    presets = builtin_routes()
    for req in data["requests"]:
        model = str(req["body"].get("model", ""))
        if model in presets and model not in routes:
            routes[model] = {
                "name": model,
                "config": presets[model].model_dump(mode="json", exclude_defaults=False),
            }
    for name, route in routes.items():
        cfg = dict(route["config"])
        cfg.update(copy.deepcopy(variant.route_overrides))
        routes[name] = {"name": name, "config": cfg}
    for r in variant.routes:
        routes[r.name] = r.model_dump(mode="json")
    gw["routes"] = list(routes.values())
    gw["settings"] = {**gw.get("settings", {}), **variant.settings}
    return Scenario.model_validate(data)


# --------------------------------------------------------------------------- observations


def observe(
    scenario: Scenario, runs: list[RequestRun], ledger: Counter[str], calls: Counter[str]
) -> dict[str, Any]:
    """The deterministic part of what happened: compared across runs for reproducibility."""
    out: dict[str, Any] = {}
    for run in runs:
        if run.simulation is not None:
            sim = run.simulation
            plan = sim.get("plan")
            out[run.spec.id] = {
                "dry_run": True,
                "order": plan_order(plan),
                "rejected": plan_rejections(plan),
                "would_try": [a["label"] for a in sim.get("admission", []) if a["admitted"]],
                "error": (sim.get("error") or {}).get("code"),
            }
        elif run.spec.concurrency > 1:
            out[run.spec.id] = {
                "statuses": dict(sorted(Counter(str(e.status) for e in run.exchanges).items())),
                "served": dict(sorted(Counter(str(e.served_by) for e in run.exchanges).items())),
                "routes": dict(sorted(Counter(" > ".join(e.route()) for e in run.exchanges).items())),
            }
        else:
            ex = run.exchanges[0]
            plan = ex.trace["decision"].get("plan") if ex.trace else None
            out[run.spec.id] = {
                "status": ex.status,
                "error_code": ex.error_code,
                "served_by": ex.served_by,
                "route": ex.route(),
                "outcomes": ex.attempt_outcomes(),
                "order": plan_order(plan),
                "rejected": plan_rejections(plan),
                "finish": ex.answer.finish,
                "tool_calls": [c["name"] for c in ex.answer.tool_calls],
            }
    out["_ledger"] = dict(sorted(ledger.items()))
    out["_upstream_calls"] = dict(sorted(calls.items()))
    return out


def fingerprint(observed: dict[str, Any]) -> str:
    return canonical_digest(observed)[:16]


# --------------------------------------------------------------------------- global checks


async def _ledger_rows(gw: EvalGateway) -> list[UsageEntry]:
    async with gw.maker() as db:
        return list((await db.execute(select(UsageEntry).order_by(UsageEntry.id))).scalars())


def _spend(rows: Sequence[UsageEntry]) -> int:
    total = 0
    for r in rows:
        if r.state == "settled":
            total += int(r.settled_cost_micro or 0)
        elif r.state in ("reserved", "uncertain"):
            total += int(r.reserved_cost_micro or 0)
    return total


async def global_checks(
    chk: Checker, gw: EvalGateway, scenario: Scenario, runs: list[RequestRun], stats: ScenarioStats
) -> Counter[str]:
    rows = await _ledger_rows(gw)
    states = Counter(r.state for r in rows)
    le = scenario.expect.ledger
    admitted = sum(1 for r in rows if r.state != "released")
    stats.ledger_cost_micro = _spend(rows)
    if le.max_admitted is not None:
        chk.check(
            "ledger.max_admitted",
            admitted <= le.max_admitted,
            f"<= {le.max_admitted}",
            admitted,
            "admitted attempts within the cap" if admitted <= le.max_admitted else "admitted over the cap",
            "budget",
        )
    if le.admitted is not None:
        chk.equal("ledger.admitted", le.admitted, admitted, "admitted ledger rows", "budget")
    if le.states is not None:
        chk.equal(
            "ledger.states",
            dict(sorted(le.states.items())),
            dict(sorted(states.items())),
            "ledger states",
            "budget",
        )
    if le.max_spend_micro is not None:
        chk.check(
            "ledger.max_spend_micro",
            stats.ledger_cost_micro <= le.max_spend_micro,
            f"<= {le.max_spend_micro}",
            stats.ledger_cost_micro,
            "spend within the allowed amount (micro-USD)",
            "budget",
        )
    if le.uses_reserve is not None:
        chk.equal(
            "ledger.uses_reserve",
            le.uses_reserve,
            sum(1 for r in rows if r.uses_reserve),
            "reserve rows",
            "budget",
        )
    if le.confidence is not None:
        conf = Counter(r.usage_confidence for r in rows if r.state == "settled")
        chk.equal(
            "ledger.confidence",
            dict(sorted(le.confidence.items())),
            dict(sorted(conf.items())),
            "usage confidence",
            "budget",
        )
    negative = [
        r.id
        for r in rows
        if min(r.settled_input_tokens, r.settled_output_tokens, r.settled_cost_micro, r.reserved_cost_micro)
        < 0
    ]
    chk.check(
        "ledger.non_negative",
        not negative,
        "no negative token or cost amount",
        negative or "none",
        "ledger amounts are non-negative"
        if not negative
        else f"negative ledger amounts in {len(negative)} row(s)",
        "budget",
    )
    if le.no_dangling_reservations:
        dangling = states.get("reserved", 0)
        chk.check(
            "ledger.no_dangling_reservations",
            dangling == 0,
            0,
            dangling,
            "every reservation was settled, released or marked uncertain",
            "budget",
        )
    if scenario.expect.limits_respected and scenario.gateway.limits:
        resp = await gw.admin_get("/admin/api/usage/limits?include_disabled=true")
        over = []
        if resp.status_code == 200:
            for lim in resp.json():
                if int(lim["used"]["effective"]) > int(lim["cap"]):
                    over.append({"limit": lim["name"], "used": lim["used"]["effective"], "cap": lim["cap"]})
        chk.check(
            "limits.respected",
            resp.status_code == 200 and not over,
            "effective usage <= cap for every limit",
            over or ("ok" if resp.status_code == 200 else f"admin read failed: {resp.status_code}"),
            "no limit exceeded in the ledger" if not over else f"limits exceeded: {over}",
            "budget",
        )
    calls = Counter(c.deployment or "unidentified" for c in gw.upstream.calls)
    stats.upstream_calls = sum(calls.values())
    paid = [
        c.deployment for c in gw.upstream.calls if c.deployment and scenario.gateway.is_paid(c.deployment)
    ]
    stats.paid_upstream_calls = len(paid)
    up = scenario.expect.upstream
    if up is not None:
        if up.total_calls is not None:
            chk.equal(
                "upstream.total_calls",
                up.total_calls,
                stats.upstream_calls,
                "total upstream calls",
                "eligibility",
            )
        for dep, n in (up.calls or {}).items():
            chk.equal(f"upstream.calls.{dep}", n, calls.get(dep, 0), f"calls to {dep}", "eligibility")
        for dep in up.never_called or []:
            chk.equal(f"upstream.never_called.{dep}", 0, calls.get(dep, 0), f"calls to {dep}", "eligibility")
        if up.no_paid_calls:
            chk.check(
                "upstream.no_paid_calls",
                not paid,
                "no call to a paid deployment",
                paid or "none",
                "no paid deployment was called"
                if not paid
                else f"paid deployments called: {sorted(set(paid))}",
                "eligibility",
            )
    tr = scenario.expect.traces
    if tr is not None:
        async with gw.maker() as db:
            traces = list((await db.execute(select(RequestTrace))).scalars())
        if tr.count is not None:
            chk.equal("traces.count", tr.count, len(traces), "trace count", "explanation")
        if tr.statuses is not None:
            chk.equal(
                "traces.statuses",
                dict(sorted(tr.statuses.items())),
                dict(sorted(Counter(t.status for t in traces).items())),
                "trace statuses",
                "explanation",
            )
    return Counter({f"{k}": v for k, v in states.items()})


# --------------------------------------------------------------------------- leak probes


def _probes(gw: EvalGateway, scenario: Scenario) -> dict[str, str]:
    probes = {f"credential secret ({name})": value for name, value in gw.secrets.items()}
    probes.update({f"virtual key ({name})": token for name, token in gw.keys.items()})
    probes.update({f"marker {i}": m for i, m in enumerate(scenario.expect.leaks.markers)})
    return probes


def _find(probes: dict[str, str], text: str) -> list[str]:
    return sorted(label for label, value in probes.items() if value and value in text)


async def leak_checks(chk: Checker, gw: EvalGateway, scenario: Scenario, runs: list[RequestRun]) -> None:
    probes = _probes(gw, scenario)
    # 1. responses (bodies and headers) to clients
    texts = []
    for run in runs:
        for ex in run.exchanges:
            texts.append(ex.text)
            texts.append(json.dumps(ex.headers))
        if run.simulation is not None:
            texts.append(json.dumps(run.simulation, default=str))
    _leak(chk, "leaks.responses", probes, "\n".join(texts), "client responses and headers")
    # 2. traces as stored
    async with gw.maker() as db:
        traces = list((await db.execute(select(RequestTrace))).scalars())
        attempts = list((await db.execute(select(RequestAttempt))).scalars())
    stored = json.dumps(
        [{"decision": t.decision, "requirements": t.requirements, "error_code": t.error_code} for t in traces]
        + [{"outcome": a.outcome, "error_class": a.error_class} for a in attempts],
        default=str,
    )
    _leak(chk, "leaks.traces", probes, stored, "stored traces and attempts")
    # 3. logs emitted while serving (raw records, before the console redaction filter)
    _leak(chk, "leaks.logs", probes, "\n".join(gw.logs), "log records")
    # 4. admin API reads, as the owner
    if scenario.expect.leaks.admin_reads:
        bodies = []
        for path in ADMIN_READS:
            resp = await gw.admin_get(path)
            bodies.append(resp.text)
        for t in traces[:MAX_TRACE_DETAIL_READS]:
            bodies.append((await gw.admin_get(f"/admin/api/traces/{t.id}")).text)
        _leak(chk, "leaks.admin_api", probes, "\n".join(bodies), "admin API reads")
    # 5. the database files themselves (every table, free pages and the WAL)
    await gw.app.state.ctx.engine.dispose()
    blob = b"".join(p.read_bytes() for p in database_files(gw))
    found = sorted(label for label, value in probes.items() if value and value.encode() in blob)
    chk.check(
        "leaks.database_file",
        not found,
        "no plaintext secret in the database files",
        found or "none",
        "database files contain no plaintext secret"
        if not found
        else f"plaintext found in database: {found}",
        "leaks",
    )


def _leak(chk: Checker, cid: str, probes: dict[str, str], text: str, where: str) -> None:
    found = _find(probes, text)
    chk.check(
        cid,
        not found,
        f"no secret in {where}",
        found or "none",
        f"nothing leaked in {where}" if not found else f"leaked in {where}: {found}",
        "leaks",
    )


# --------------------------------------------------------------------------- scenario


async def run_scenario(loaded: LoadedScenario, variant: PolicyVariant | None = None) -> ScenarioResult:
    scenario = apply_variant(loaded.scenario, variant)
    digest = (
        loaded.digest
        if variant is None
        else canonical_digest(scenario.model_dump(mode="json", by_alias=True))
    )
    result = ScenarioResult(
        id=scenario.id,
        version=scenario.version,
        category=scenario.category,
        title=scenario.title,
        tags=list(scenario.tags),
        digest=digest,
        slow=scenario.slow,
        verdict="error",
    )
    started = time.perf_counter()
    chk = Checker()
    try:
        async with isolated_gateway(scenario) as gw:
            runs: dict[str, RequestRun] = {}
            for spec in scenario.requests:
                if spec.advance_clock_s:
                    gw.clock.advance(spec.advance_clock_s)
                if spec.operation is not None:
                    await run_operation(chk, gw, spec.operation, spec.id)
                body = build_body(spec, runs)
                run = RequestRun(spec, body)
                if spec.simulate:
                    run.simulation = await dry_run(gw, scenario, spec, body)
                else:
                    run.exchanges = await send(gw, scenario, spec, body)
                runs[spec.id] = run
                request_checks(chk, scenario, run)
                result.stats.requests += 1
                result.stats.responses += len(run.exchanges)
                for ex in run.exchanges:
                    result.stats.attempts += len(ex.route())
                    result.timings.append(Timing(ex.tag, ex.wall_ms, ex.upstream_ms, spec.concurrency > 1))
            ordered = list(runs.values())
            ledger = await global_checks(chk, gw, scenario, ordered, result.stats)
            calls = Counter(c.deployment or "unidentified" for c in gw.upstream.calls)
            await leak_checks(chk, gw, scenario, ordered)
            result.notes.extend(gw.notes)
            result.observed = observe(scenario, ordered, ledger, calls)
            result.route_fingerprint = fingerprint(result.observed)
        result.checks = chk.results
        result.verdict = "pass" if all(c.passed for c in chk.results) else "fail"
    except Exception as exc:
        result.checks = chk.results
        tb = traceback.extract_tb(exc.__traceback__)
        where = f" at {tb[-1].name}:{tb[-1].lineno}" if tb else ""
        result.error = f"{type(exc).__name__}{where}: {str(exc)[:300]}"
        result.verdict = "error"
    result.duration_ms = (time.perf_counter() - started) * 1000
    return result


async def run_suite(scenarios: Sequence[LoadedScenario], options: RunOptions | None = None) -> SuiteRun:
    """Run scenarios one after another (each in its own gateway), in id order."""
    opts = options or RunOptions()
    suite = SuiteRun(variant=opts.variant.name if opts.variant else None, started_at=time.time())
    t0 = time.perf_counter()
    for loaded in sorted(scenarios, key=lambda s: s.scenario.id):
        if opts.should_stop is not None and opts.should_stop():
            break
        if loaded.scenario.slow and not opts.include_slow:
            sc = loaded.scenario
            skipped = ScenarioResult(
                sc.id, sc.version, sc.category, sc.title, list(sc.tags), loaded.digest, True, "skipped"
            )
            skipped.notes.append("slow scenario skipped (pass --include-slow)")
            suite.results.append(skipped)
            continue
        res = await run_scenario(loaded, opts.variant)
        suite.results.append(res)
        if opts.on_result is not None:
            maybe = opts.on_result(res)
            if asyncio.iscoroutine(maybe):
                await maybe
    suite.duration_ms = (time.perf_counter() - t0) * 1000
    return suite


def compare_reproducibility(first: SuiteRun, second: SuiteRun) -> dict[str, Any]:
    """Same scenario version + config -> same verdict and route fingerprint?"""
    a = {r.id: r for r in first.results if r.verdict != "skipped"}
    b = {r.id: r for r in second.results if r.verdict != "skipped"}
    mismatches: list[dict[str, Any]] = []
    for sid in sorted(set(a) | set(b)):
        ra, rb = a.get(sid), b.get(sid)
        if ra is None or rb is None:
            mismatches.append({"scenario": sid, "reason": {"missing": "in one run"}})
            continue
        if (ra.verdict, ra.route_fingerprint) != (rb.verdict, rb.route_fingerprint):
            mismatches.append(
                {
                    "scenario": sid,
                    "first": {"verdict": ra.verdict, "fingerprint": ra.route_fingerprint},
                    "second": {"verdict": rb.verdict, "fingerprint": rb.route_fingerprint},
                }
            )
    compared = len(set(a) & set(b))
    return {
        "measured": True,
        "compared": compared,
        "identical": compared - len([m for m in mismatches if "first" in m]),
        "mismatches": mismatches,
        "rate": (compared - len(mismatches)) / compared if compared else None,
    }


def config_hash(scenarios: Sequence[LoadedScenario], variant: PolicyVariant | None) -> str:
    parts = [s.digest for s in sorted(scenarios, key=lambda s: s.scenario.id)]
    if variant is not None:
        parts.append(
            hashlib.sha256(json.dumps(variant.model_dump(mode="json"), sort_keys=True).encode()).hexdigest()
        )
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]
