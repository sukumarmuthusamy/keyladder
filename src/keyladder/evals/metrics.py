"""Release-gate metrics (blueprint §13 "Measurement and gates") computed from a suite run."""

from __future__ import annotations

import math
import statistics
from collections.abc import Sequence
from typing import Any

from keyladder.evals.results import ScenarioResult

REPRO_DEFINITION = "same fixture, version, stub scenario and config yield the same route and verdict"
STUB_LABEL = "synthetic in-process stub (scripted mock upstream, no sockets); this machine"

#: (key, gate tag, definition, release target)
RATE_GATES: tuple[tuple[str, str, str, str], ...] = (
    (
        "route_eligibility_correctness",
        "eligibility",
        "eligible/ineligible deployments selected according to constraints (route, plan, rejections, "
        "paid/free, never-called checks)",
        "100% on sealed synthetic compatibility cases",
    ),
    (
        "fallback_success",
        "fallback",
        "eligible pre-response errors recovered (and unsafe ones not retried) without breaking semantics",
        "100% in the deterministic stub-provider suite",
    ),
    (
        "tool_call_preservation",
        "tool_preservation",
        "valid tool ids, schema-valid arguments, finish reasons and ids intact across turns and fallback",
        "100% on supported protocol fixtures",
    ),
    (
        "json_schema_validity",
        "json_validity",
        "schema-valid outputs / strict-JSON fixture requests (stub output; not model behaviour)",
        "100% on synthetic provider fixtures",
    ),
    (
        "routing_explanation_completeness",
        "explanation",
        "every rejection, admission denial and failed attempt carries a reason code",
        "100% on the fixture suite",
    ),
    (
        "protocol_conformance",
        "protocol",
        "normalised response shape, status/error codes, headers, stream terminators and error events",
        "100% (not a blueprint gate; reported for completeness)",
    ),
)
COUNT_GATES: tuple[tuple[str, str, str, str], ...] = (
    (
        "budget_violations",
        "budget",
        "admitted over a hard cap, spend over the allowed amount, dangling "
        "reservations, negative amounts (verified in the ledger)",
        "0 under the documented test load",
    ),
    (
        "secret_leaks",
        "leaks",
        "plaintext credential secret / virtual key / marker found in responses, traces, "
        "logs, admin reads or database files",
        "0 in automated leakage probes",
    ),
)


def percentile(values: Sequence[float], q: float) -> float | None:
    """Nearest-rank percentile (q in [0, 100])."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(q / 100 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def _checks(results: Sequence[ScenarioResult], gate: str) -> tuple[int, int, list[str]]:
    total = passed = 0
    failing: list[str] = []
    for r in results:
        for c in r.checks:
            if c.gate != gate:
                continue
            total += 1
            if c.passed:
                passed += 1
            else:
                failing.append(f"{r.id}:{c.id}")
    return passed, total, failing


def overhead_summary(results: Sequence[ScenarioResult]) -> dict[str, Any]:
    values = [t.overhead_ms for r in results for t in r.timings if not t.concurrent]
    if not values:
        return {"measured": False, "reason": "no sequential requests were timed"}
    return {
        "measured": True,
        "label": STUB_LABEL,
        "definition": "gateway wall time minus time spent inside the scripted upstream, "
        "per sequential request",
        "count": len(values),
        "p50_ms": round(percentile(values, 50) or 0, 3),
        "p95_ms": round(percentile(values, 95) or 0, 3),
        "max_ms": round(max(values), 3),
        "mean_ms": round(statistics.fmean(values), 3),
        "stdev_ms": round(statistics.pstdev(values), 3) if len(values) > 1 else 0.0,
        "note": "every scenario uses a fresh gateway, so most timed requests are the first (cold) request "
        "of their process-local database; includes SQLite admission, settlement and trace writes. See "
        "docs/benchmarks.md for warm steady-state overhead. Timings are not deterministic and never affect "
        "verdicts",
    }


def compute_gates(
    results: Sequence[ScenarioResult], reproducibility: dict[str, Any] | None
) -> list[dict[str, Any]]:
    ran = [r for r in results if r.verdict != "skipped"]
    gates: list[dict[str, Any]] = []
    for key, tag, definition, target in RATE_GATES:
        passed, total, failing = _checks(ran, tag)
        if total == 0:
            gates.append(
                {
                    "key": key,
                    "definition": definition,
                    "target": target,
                    "status": "not_measured",
                    "reason": "no check in this run counts toward this gate",
                }
            )
            continue
        rate = passed / total
        gates.append(
            {
                "key": key,
                "definition": definition,
                "target": target,
                "status": "pass" if passed == total else "fail",
                "value": round(rate * 100, 2),
                "unit": "%",
                "passed": passed,
                "total": total,
                "failing": failing[:50],
            }
        )
    for key, tag, definition, target in COUNT_GATES:
        passed, total, failing = _checks(ran, tag)
        gates.append(
            {
                "key": key,
                "definition": definition,
                "target": target,
                "status": ("pass" if not failing else "fail") if total else "not_measured",
                "value": len(failing),
                "unit": "violations",
                "passed": passed,
                "total": total,
                "failing": failing[:50],
            }
        )
    if reproducibility is None or not reproducibility.get("measured"):
        gates.append(
            {
                "key": "evaluation_reproducibility",
                "definition": REPRO_DEFINITION,
                "target": "100% in deterministic replay",
                "status": "not_measured",
                "reason": "single run; pass --check-reproducibility to replay the suite and compare",
            }
        )
    else:
        repro_rate: float | None = reproducibility.get("rate")
        gates.append(
            {
                "key": "evaluation_reproducibility",
                "definition": REPRO_DEFINITION,
                "target": "100% in deterministic replay",
                "status": "pass" if repro_rate == 1 else "fail",
                "value": round((repro_rate or 0) * 100, 2),
                "unit": "%",
                "passed": reproducibility.get("compared", 0) - len(reproducibility.get("mismatches", [])),
                "total": reproducibility.get("compared", 0),
                "failing": [m["scenario"] for m in reproducibility.get("mismatches", [])],
            }
        )
    overhead = overhead_summary(ran)
    gates.append(
        {
            "key": "added_overhead_p50_p95",
            "definition": "gateway total less upstream response time in the repeatable local stub test",
            "target": "record and compare; no hidden slow cases (the max is reported)",
            "status": "recorded" if overhead.get("measured") else "not_measured",
            **({"value": overhead} if overhead.get("measured") else {"reason": overhead.get("reason")}),
        }
    )
    gates.append(
        {
            "key": "cost_estimation_accuracy",
            "definition": "abs difference against provider-reported cost on tested models",
            "target": "publish confidence bands",
            "status": "not_measured",
            "reason": "needs provider-reported cost from real providers; the stub reports tokens only and "
            "fixture prices are synthetic, so any number here would be meaningless",
        }
    )
    return gates
