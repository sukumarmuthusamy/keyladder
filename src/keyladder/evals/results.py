"""Result types of an evaluation run (all JSON-serialisable through :func:`as_dict`)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

Verdict = Literal["pass", "fail", "error", "skipped"]


@dataclass
class CheckResult:
    id: str
    passed: bool
    expected: Any
    actual: Any
    reason: str
    gate: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Timing:
    """Wall time of one client call and the time spent inside the scripted upstream for it (ms)."""

    request: str
    wall_ms: float
    upstream_ms: float
    concurrent: bool

    @property
    def overhead_ms(self) -> float:
        return max(0.0, self.wall_ms - self.upstream_ms)


@dataclass
class ScenarioStats:
    requests: int = 0
    responses: int = 0
    attempts: int = 0
    upstream_calls: int = 0
    #: settled cost plus reserved cost of uncertain/reserved rows (micro-USD); fixtures price free models 0.
    ledger_cost_micro: int = 0
    paid_upstream_calls: int = 0


@dataclass
class ScenarioResult:
    id: str
    version: int
    category: str
    title: str
    tags: list[str]
    digest: str
    slow: bool
    verdict: Verdict
    checks: list[CheckResult] = field(default_factory=list)
    #: deterministic summary of what routing did (per request) and its hash.
    observed: dict[str, Any] = field(default_factory=dict)
    route_fingerprint: str = ""
    stats: ScenarioStats = field(default_factory=ScenarioStats)
    #: timings are *not* deterministic and never influence the verdict.
    timings: list[Timing] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    error: str | None = None
    duration_ms: float = 0.0

    @property
    def failed_checks(self) -> list[CheckResult]:
        return [c for c in self.checks if not c.passed]

    def as_dict(self, *, include_timings: bool = True) -> dict[str, Any]:
        data = {
            "id": self.id,
            "version": self.version,
            "category": self.category,
            "title": self.title,
            "tags": list(self.tags),
            "digest": self.digest,
            "slow": self.slow,
            "verdict": self.verdict,
            "checks": [c.as_dict() for c in self.checks],
            "checks_total": len(self.checks),
            "checks_failed": len(self.failed_checks),
            "observed": self.observed,
            "route_fingerprint": self.route_fingerprint,
            "stats": asdict(self.stats),
            "notes": list(self.notes),
            "error": self.error,
        }
        if include_timings:
            data["timing"] = {
                "duration_ms": round(self.duration_ms, 2),
                "calls": [
                    {
                        "request": t.request,
                        "wall_ms": round(t.wall_ms, 3),
                        "upstream_ms": round(t.upstream_ms, 3),
                        "overhead_ms": round(t.overhead_ms, 3),
                        "concurrent": t.concurrent,
                    }
                    for t in self.timings
                ],
            }
        return data
