"""Compare two evaluation reports (policy A/B, or any two stored runs)."""

from __future__ import annotations

import statistics
from typing import Any

from keyladder.evals.metrics import percentile


def _failed(report: dict[str, Any], gate: str) -> int:
    return sum(1 for r in report["scenarios"] for c in r["checks"] if c["gate"] == gate and not c["passed"])


def _rate(report: dict[str, Any], gate: str) -> str:
    checks = [c for r in report["scenarios"] for c in r["checks"] if c["gate"] == gate]
    if not checks:
        return "n/a"
    ok = sum(1 for c in checks if c["passed"])
    return f"{ok}/{len(checks)} ({ok / len(checks) * 100:.1f}%)"


def _sum_stat(report: dict[str, Any], key: str) -> int:
    return sum(int(r.get("stats", {}).get(key, 0)) for r in report["scenarios"])


def _overhead(report: dict[str, Any]) -> str:
    values = [
        c["overhead_ms"]
        for r in report["scenarios"]
        for c in (r.get("timing") or {}).get("calls", [])
        if not c["concurrent"]
    ]
    if not values:
        return "n/a"
    return f"p50 {percentile(values, 50):.2f} ms / p95 {percentile(values, 95):.2f} ms (n={len(values)})"


def _wall(report: dict[str, Any]) -> float | None:
    values = [
        c["wall_ms"]
        for r in report["scenarios"]
        for c in (r.get("timing") or {}).get("calls", [])
        if not c["concurrent"]
    ]
    return statistics.median(values) if values else None


def compare_reports(
    a: dict[str, Any], b: dict[str, Any], *, label_a: str = "A", label_b: str = "B"
) -> dict[str, Any]:
    sa = {r["id"]: r for r in a["scenarios"]}
    sb = {r["id"]: r for r in b["scenarios"]}
    scenarios = []
    for sid in sorted(set(sa) | set(sb)):
        ra, rb = sa.get(sid), sb.get(sid)
        fa = {c["id"] for c in (ra or {}).get("checks", []) if not c["passed"]}
        fb = {c["id"] for c in (rb or {}).get("checks", []) if not c["passed"]}
        scenarios.append(
            {
                "id": sid,
                "a": {
                    "verdict": ra["verdict"] if ra else "absent",
                    "failed_checks": sorted(fa),
                    "fingerprint": (ra or {}).get("route_fingerprint"),
                },
                "b": {
                    "verdict": rb["verdict"] if rb else "absent",
                    "failed_checks": sorted(fb),
                    "fingerprint": (rb or {}).get("route_fingerprint"),
                },
                "changed_checks": sorted(fa ^ fb),
                "same_route": bool(ra and rb and ra.get("route_fingerprint") == rb.get("route_fingerprint")),
            }
        )
    elig_a, elig_b = _failed(a, "eligibility"), _failed(b, "eligibility")
    budget_a, budget_b = _failed(a, "budget"), _failed(b, "budget")
    leaks_a, leaks_b = _failed(a, "leaks"), _failed(b, "leaks")
    wall_a, wall_b = _wall(a), _wall(b)
    metrics = [
        {
            "label": "scenarios passed",
            "a": a["summary"]["scenarios"]["pass"],
            "b": b["summary"]["scenarios"]["pass"],
        },
        {"label": "eligibility mistakes (failed eligibility checks)", "a": elig_a, "b": elig_b},
        {"label": "fallback correctness", "a": _rate(a, "fallback"), "b": _rate(b, "fallback")},
        {
            "label": "tool-call preservation",
            "a": _rate(a, "tool_preservation"),
            "b": _rate(b, "tool_preservation"),
        },
        {"label": "budget violations", "a": budget_a, "b": budget_b},
        {"label": "secret leaks", "a": leaks_a, "b": leaks_b},
        {
            "label": "upstream attempts (dispatches)",
            "a": _sum_stat(a, "attempts"),
            "b": _sum_stat(b, "attempts"),
        },
        {
            "label": "upstream calls observed",
            "a": _sum_stat(a, "upstream_calls"),
            "b": _sum_stat(b, "upstream_calls"),
        },
        {
            "label": "calls to paid deployments",
            "a": _sum_stat(a, "paid_upstream_calls"),
            "b": _sum_stat(b, "paid_upstream_calls"),
        },
        {
            "label": "estimated cost (ledger, synthetic prices, micro-USD)",
            "a": _sum_stat(a, "ledger_cost_micro"),
            "b": _sum_stat(b, "ledger_cost_micro"),
        },
        {"label": "added overhead on the stub", "a": _overhead(a), "b": _overhead(b)},
        {
            "label": "median client wall time on the stub (sequential requests, ms)",
            "a": round(wall_a, 2) if wall_a is not None else "n/a",
            "b": round(wall_b, 2) if wall_b is not None else "n/a",
        },
    ]
    fb_a, fb_b = _failed(a, "fallback"), _failed(b, "fallback")
    safety_a = elig_a + fb_a + budget_a + leaks_a
    safety_b = elig_b + fb_b + budget_b + leaks_b
    if safety_a == safety_b:
        verdict = f"no difference in safety mistakes ({safety_a} each); compare attempts and cost above"
    else:
        winner = label_a if safety_a < safety_b else label_b
        verdict = (
            f"{winner} wins: {min(safety_a, safety_b)} vs {max(safety_a, safety_b)} safety mistakes "
            f"(eligibility + fallback + budget + leak checks failed) — checks differ in "
            f"{sum(1 for s in scenarios if s['changed_checks'])} scenario(s)"
        )
    return {
        "a": {"label": label_a, "config_hash": a["suite"]["config_hash"], "verdict": a["summary"]["verdict"]},
        "b": {"label": label_b, "config_hash": b["suite"]["config_hash"], "verdict": b["summary"]["verdict"]},
        "metrics": metrics,
        "verdict": verdict,
        "scenarios": scenarios,
        "synthetic": True,
    }
