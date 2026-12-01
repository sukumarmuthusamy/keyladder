"""The runner must detect failures (it must not pass everything), be deterministic and stay isolated."""

from __future__ import annotations

import pytest

from keyladder.evals.loader import load_suite
from keyladder.evals.runner import RunOptions, compare_reproducibility, run_scenario, run_suite
from tests.evals.conftest import SUITE, loaded, scenario


async def test_passing_scenario_passes_with_expected_vs_actual() -> None:
    res = await run_scenario(loaded())
    assert res.verdict == "pass", [c.reason for c in res.failed_checks]
    route = next(c for c in res.checks if c.id == "r1.route")
    assert route.expected == route.actual == ["G1/mock-text", "Q1/mock-text"]
    assert route.gate == "fallback"
    assert {c.gate for c in res.checks} >= {"fallback", "leaks", "explanation", "budget"}
    assert res.route_fingerprint and res.timings and res.timings[0].wall_ms > 0


async def test_broken_expectation_is_detected() -> None:
    data = scenario()
    data["requests"][0]["expect"]["served_by"] = "G1/mock-text"  # wrong on purpose
    res = await run_scenario(loaded(data))
    assert res.verdict == "fail"
    bad = {c.id: c for c in res.failed_checks}
    assert set(bad) == {"r1.served_by"}
    assert bad["r1.served_by"].expected == "G1/mock-text"
    assert bad["r1.served_by"].actual == "Q1/mock-text"
    assert "expected 'G1/mock-text', got 'Q1/mock-text'" in bad["r1.served_by"].reason


async def test_wrong_ledger_and_upstream_expectations_are_detected() -> None:
    data = scenario(
        expect={"ledger": {"states": {"settled": 1}, "max_admitted": 1}, "upstream": {"total_calls": 1}}
    )
    res = await run_scenario(loaded(data))
    failed = {c.id for c in res.failed_checks}
    assert {"ledger.states", "ledger.max_admitted", "upstream.total_calls"} <= failed
    assert next(c for c in res.checks if c.id == "ledger.max_admitted").gate == "budget"


async def test_leak_probe_detects_a_marker_that_is_present() -> None:
    """Negative control: the mock echoes the prompt, so a marker placed in the prompt must be found."""
    data = scenario()
    data["requests"][0]["body"]["messages"][0]["content"] = "canary-LEAK-0123456789"
    data["expect"]["leaks"] = {"markers": ["canary-LEAK-0123456789"], "admin_reads": False}
    res = await run_scenario(loaded(data))
    leak = next(c for c in res.checks if c.id == "leaks.responses")
    assert not leak.passed and leak.actual == ["marker 0"]
    # traces never store prompts: the stored-trace probe stays clean
    assert next(c for c in res.checks if c.id == "leaks.traces").passed


async def test_hostile_upstream_echoing_the_secret_is_scrubbed() -> None:
    data = scenario()
    data["upstream"] = {
        "G1/mock-text": {"default": {"status": 500, "json": {"error": {"message": "bad key {{secret:G1}}"}}}},
        "Q1/mock-text": {"default": {"status": 500, "json": {"error": {"message": "bad key {{secret:Q1}}"}}}},
    }
    data["requests"][0]["expect"] = {"status": 502}
    data["expect"] = {}
    res = await run_scenario(loaded(data))
    assert res.verdict == "pass", [c.reason for c in res.failed_checks]
    assert all(c.passed for c in res.checks if c.gate == "leaks")
    assert sum(1 for c in res.checks if c.gate == "leaks") == 5


async def test_crash_is_an_error_verdict_not_a_pass() -> None:
    data = scenario()
    data["gateway"]["limits"] = [
        {"name": "bad", "scope_type": "galaxy", "metric": "requests", "window_kind": "day", "cap": 1}
    ]
    res = await run_scenario(loaded(data))
    assert res.verdict == "error" and res.error


async def test_environment_credentials_never_enter_an_evaluation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KEYLADDER_CREDENTIAL__GROQ__REAL", "gsk_not-a-real-key-but-pretend-000000000")
    res = await run_scenario(loaded())
    assert res.verdict == "pass", [c.reason for c in res.failed_checks]
    # the eval harness starts its gateway with the env import off (final review F3): nothing to remove
    assert not any("environment-imported" in n for n in res.notes)
    assert res.observed["_upstream_calls"] == {"G1/mock-text": 1, "Q1/mock-text": 1}


async def test_slow_scenarios_are_skipped_unless_requested() -> None:
    res = await run_suite([loaded(scenario(slow=True))])
    assert [r.verdict for r in res.results] == ["skipped"]
    res = await run_suite([loaded(scenario(slow=True))], RunOptions(include_slow=True))
    assert [r.verdict for r in res.results] == ["pass"]


DETERMINISM_SUBSET = (
    "policy.strategy-weighted",
    "policy.strategy-round-robin",
    "policy.strategy-latency",
    "reliability.429-then-success",
    "reliability.circuit-breaker",
    "spending.concurrency-100",
    "spending.shared-pool-limit",
    "agent.tool-round-trip-fallback",
)


async def test_runner_is_deterministic_on_replay() -> None:
    """Same scenario version + config -> same verdict and route fingerprint (incl. 100-way concurrency)."""
    suite = [s for s in load_suite(SUITE) if s.scenario.id in DETERMINISM_SUBSET]
    assert len(suite) == len(DETERMINISM_SUBSET)
    first = await run_suite(suite)
    second = await run_suite(suite)
    rep = compare_reproducibility(first, second)
    assert rep["rate"] == 1.0 and rep["mismatches"] == [], rep
    assert [r.observed for r in first.results] == [r.observed for r in second.results]
    assert all(r.verdict == "pass" for r in first.results), [
        (r.id, [c.reason for c in r.failed_checks]) for r in first.results if r.verdict != "pass"
    ]


async def test_reproducibility_comparison_flags_a_difference() -> None:
    a = await run_suite([loaded()])
    b = await run_suite([loaded()])
    b.results[0].route_fingerprint = "different"
    rep = compare_reproducibility(a, b)
    assert rep["rate"] == 0.0 and rep["mismatches"][0]["scenario"] == "test.ladder"


async def test_operation_checks_are_recorded_and_can_fail() -> None:
    """The operations steps add their own checks; a wrong expectation after the step is still caught."""
    for kind, expected in (
        ("backup_restore", {"backup_encrypted", "restored_rows"}),
        ("restart_without_master_key", {"startup_refused", "data_untouched"}),
        ("failed_migration", {"upgrade_failed", "revision_unchanged", "rolled_back"}),
    ):
        data = scenario(category="operations", expect={})
        data["requests"].append(
            {
                "id": "after",
                "operation": {"kind": kind},
                "body": {"model": "auto", "messages": [{"role": "user", "content": "again"}]},
                "expect": {"status": 418},  # wrong on purpose: the request is served (200)
            }
        )
        res = await run_scenario(loaded(data))
        ops = {c.id.rsplit(".", 1)[-1]: c for c in res.checks if c.id.startswith("operation.after.")}
        assert set(ops) == expected, kind
        assert all(c.passed for c in ops.values()), [(c.id, c.reason) for c in ops.values()]
        assert res.verdict == "fail" and {c.id for c in res.failed_checks} == {"after.status"}, kind
