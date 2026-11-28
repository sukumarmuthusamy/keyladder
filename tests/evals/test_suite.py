"""The bundled scenario suite is the CI gate: every non-slow scenario must pass on the stub."""

from __future__ import annotations

import pytest

from keyladder.evals.loader import load_suite
from keyladder.evals.report import build_report
from keyladder.evals.runner import RunOptions, run_suite
from tests.evals.conftest import SUITE


async def test_bundled_suite_passes() -> None:
    suite = load_suite(SUITE)
    run = await run_suite(suite)
    bad = {
        r.id: (r.error or [f"{c.id}: {c.reason}" for c in r.failed_checks])
        for r in run.results
        if r.verdict in ("fail", "error")
    }
    assert bad == {}
    doc = build_report(suite, run)
    gates = {g["key"]: g for g in doc["gates"]}
    for key in (
        "route_eligibility_correctness",
        "fallback_success",
        "tool_call_preservation",
        "json_schema_validity",
        "routing_explanation_completeness",
        "budget_violations",
        "secret_leaks",
    ):
        assert gates[key]["status"] == "pass", gates[key]


@pytest.mark.slow
async def test_slow_scenarios_pass() -> None:
    suite = [s for s in load_suite(SUITE) if s.scenario.slow]
    assert suite
    run = await run_suite(suite, RunOptions(include_slow=True))
    assert all(r.verdict == "pass" for r in run.results), [
        (r.id, r.error, [c.reason for c in r.failed_checks]) for r in run.results
    ]
