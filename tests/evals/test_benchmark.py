"""The comparison benchmark measures every setup with the same stub; Keyladder's safety invariants hold."""

from __future__ import annotations

from pathlib import Path

from benchmarks import run as bench


async def test_benchmark_cases_and_scoring() -> None:
    scored = bench.score(await bench.run_cases())
    kl, naive, direct = scored["keyladder"], scored["naive"], scored["direct"]
    assert kl["requests"] == naive["requests"] == direct["requests"] == sum(c.requests for c in bench.CASES)
    assert kl["eligibility_mistakes"] == kl["unsafe_retries"] == kl["budget_violations"] == 0
    assert kl["calls_to_paid_deployments"] == 0
    assert kl["correct"] == kl["requests"]
    assert kl["visibility"] == 1.0 and naive["visibility"] == 0.0
    # the naive reference really does make the mistakes it is designed to show
    assert naive["unsafe_retries"] >= 3 and naive["calls_to_paid_deployments"] >= 1
    assert naive["eligibility_mistakes"] > 0 and direct["eligibility_mistakes"] > 0
    assert naive["budget_violations"] == direct["budget_violations"] == 2
    # same stub for everyone: the healthy case reaches the same first deployment
    for s in (kl, naive, direct):
        assert s["cases"]["healthy"]["calls"] == [["P1/text-free"]]


def test_benchmark_writes_results(tmp_path: Path) -> None:
    assert bench.main(["--iterations", "10", "--warmup", "2", "--out", str(tmp_path)]) == 0
    files = sorted(p.suffix for p in tmp_path.iterdir())
    assert files == [".json", ".md"]
    md = next(tmp_path.glob("*.md")).read_text()
    assert "not a real-provider benchmark" in md and "LiteLLM: **not run**" in md
