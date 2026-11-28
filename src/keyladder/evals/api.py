"""High-level entry points shared by the CLI and the admin API."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from keyladder.evals.compare import compare_reports
from keyladder.evals.loader import LoadedScenario
from keyladder.evals.report import build_report
from keyladder.evals.results import ScenarioResult
from keyladder.evals.runner import RunOptions, compare_reproducibility, run_suite
from keyladder.evals.schema import PolicyVariant


@dataclass
class EvalRequest:
    scenarios: Sequence[LoadedScenario]
    include_slow: bool = False
    check_reproducibility: bool = False
    compare_policy: PolicyVariant | None = None
    suite_label: str = "evals/scenarios"
    on_result: Callable[[ScenarioResult], Awaitable[None] | None] | None = None
    should_stop: Callable[[], bool] | None = None


def select(scenarios: Sequence[LoadedScenario], ids: Sequence[str] | None) -> list[LoadedScenario]:
    """Scenarios whose id equals, or starts with ``<prefix>.``, one of ``ids`` (all when empty)."""
    if not ids:
        return list(scenarios)
    out = []
    for s in scenarios:
        sid = s.scenario.id
        if any(sid == i or sid.startswith(i.rstrip(".") + ".") or s.scenario.category == i for i in ids):
            out.append(s)
    return out


async def execute(req: EvalRequest) -> dict[str, Any]:
    """Run the suite (plus an optional replay and policy variant) and return the redacted report."""
    opts = RunOptions(include_slow=req.include_slow, on_result=req.on_result, should_stop=req.should_stop)
    first = await run_suite(req.scenarios, opts)
    reproducibility = None
    if req.check_reproducibility:
        second = await run_suite(
            req.scenarios, RunOptions(include_slow=req.include_slow, should_stop=req.should_stop)
        )
        reproducibility = compare_reproducibility(first, second)
    comparison = None
    if req.compare_policy is not None:
        base = build_report(
            req.scenarios, first, reproducibility=reproducibility, suite_label=req.suite_label
        )
        variant_run = await run_suite(
            req.scenarios,
            RunOptions(
                include_slow=req.include_slow, variant=req.compare_policy, should_stop=req.should_stop
            ),
        )
        other = build_report(
            req.scenarios, variant_run, variant=req.compare_policy, suite_label=req.suite_label
        )
        comparison = compare_reports(base, other, label_a="scenario policy", label_b=req.compare_policy.name)
        comparison["b_report"] = {"summary": other["summary"], "gates": other["gates"]}
    return build_report(
        req.scenarios,
        first,
        reproducibility=reproducibility,
        comparison=comparison,
        suite_label=req.suite_label,
    )
