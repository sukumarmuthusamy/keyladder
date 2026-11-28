"""Strict priority ladder: Gemini-Primary(1) → Gemini-Secondary(2) → NVIDIA(3) → OpenRouter(4) → Groq(5)."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select

from keyladder.db.models import DeploymentHealth
from tests.integration.harness import Harness

HI = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}


async def _served_by(h: Harness, n: int = 1) -> list[str]:
    out = []
    for _ in range(n):
        r = await h.chat(h.keys["app"], HI)
        assert r.status_code == 200, r.text
        out.append(r.headers["x-keyladder-credential"])
    return out


async def test_always_primary_when_healthy(ladder: Harness) -> None:
    h = ladder
    assert await _served_by(h, 5) == ["Gemini-Primary"] * 5
    assert len(h.upstream_requests("gemini")) == 5
    for other in ("nvidia", "openrouter", "groq"):
        assert h.upstream_requests(other) == []
    rows = await h.ledger()
    primary = await h.credential_id("gemini", "Gemini-Primary")
    assert [r.credential_id for r in rows] == [primary] * 5
    assert all(r.state == "settled" for r in rows)


async def test_plan_order_is_the_ladder(ladder: Harness) -> None:
    h = ladder
    r = await h.chat(h.keys["app"], HI)
    trace = await h.trace(r.headers["x-request-id"])
    names = [c["credential"] for c in trace.decision["plan"]["candidates"]]
    # credential priority first; a credential's models follow its rank (NVIDIA and Groq serve several)
    assert list(dict.fromkeys(names)) == [
        "Gemini-Primary",
        "Gemini-Secondary",
        "NVIDIA",
        "OpenRouter",
        "Groq",
    ]
    assert [c["model"] for c in trace.decision["plan"]["candidates"]][:4] == [
        "mock-text",
        "mock-text",
        "mock-text",
        "mock-tools",
    ]


async def test_secondary_when_primary_disabled(ladder: Harness) -> None:
    h = ladder
    await h.set_credential("gemini", "Gemini-Primary", enabled=False)
    assert await _served_by(h, 2) == ["Gemini-Secondary"] * 2
    r = await h.chat(h.keys["app"], HI)
    trace = await h.trace(r.headers["x-request-id"])
    rejected = {x["credential"]: x["reasons"] for x in trace.decision["plan"]["rejected"]}
    assert rejected["Gemini-Primary"] == ["credential_disabled"]
    await h.set_credential("gemini", "Gemini-Primary", enabled=True)
    assert await _served_by(h) == ["Gemini-Primary"]


async def test_secondary_when_primary_rate_limited_then_back_after_cooldown(ladder: Harness) -> None:
    h = ladder
    h.queue("gemini", "mock-text", {"behavior": "mock-429"})  # next gemini call (the primary) gets 429
    r = await h.chat(h.keys["app"], HI)
    assert r.status_code == 200, r.text
    assert r.headers["x-keyladder-credential"] == "Gemini-Secondary"
    assert r.headers["x-keyladder-attempts"] == "2"
    attempts = await h.attempts(r.headers["x-request-id"])
    assert [(a.outcome, a.error_class) for a in attempts] == [("error", "rate_limited"), ("success", None)]
    assert attempts[0].retry_after_s == 7
    rows = await h.ledger()
    assert [r_.state for r_ in rows] == ["settled", "settled"]  # a 429 is counted as a request
    assert rows[0].settled_requests == 1 and rows[0].settled_output_tokens == 0
    # Primary is cooling down (Retry-After 7s): the next request goes straight to the secondary.
    h.reset_upstreams()
    assert await _served_by(h) == ["Gemini-Secondary"]
    assert len(h.upstream_requests("gemini")) == 1
    h.clock.advance(timedelta(seconds=8))
    assert await _served_by(h) == ["Gemini-Primary"]


async def test_secondary_when_primary_quota_exhausted(ladder: Harness) -> None:
    h = ladder
    h.queue("gemini", "mock-text", {"behavior": "mock-quota"})
    r = await h.chat(h.keys["app"], HI)
    assert r.headers["x-keyladder-credential"] == "Gemini-Secondary"
    attempts = await h.attempts(r.headers["x-request-id"])
    assert attempts[0].error_class == "quota_exhausted"
    # credential-level cooldown (no pool): default 1h without a provider hint
    assert await _served_by(h, 2) == ["Gemini-Secondary"] * 2
    h.clock.advance(timedelta(hours=1, seconds=5))
    assert await _served_by(h) == ["Gemini-Primary"]


async def test_circuit_opens_after_three_failures_and_recovers_after_probe(ladder: Harness) -> None:
    h = ladder
    for _ in range(3):
        h.queue("gemini", "mock-text", {"behavior": "mock-500"})
        assert await _served_by(h) == ["Gemini-Secondary"]
    primary = await h.credential_id("gemini", "Gemini-Primary")
    async with h.maker() as db:
        row = (
            await db.execute(select(DeploymentHealth).where(DeploymentHealth.credential_id == primary))
        ).scalar_one()
        assert row.state == "open" and row.consecutive_failures == 3 and row.trip_count == 1
    h.reset_upstreams()
    r = await h.chat(h.keys["app"], HI)
    assert r.headers["x-keyladder-credential"] == "Gemini-Secondary"
    assert len(h.upstream_requests("gemini")) == 1  # the open primary was not called
    trace = await h.trace(r.headers["x-request-id"])
    rejected = {x["credential"]: x["reasons"] for x in trace.decision["plan"]["rejected"]}
    assert "circuit_open" in rejected["Gemini-Primary"]
    # After the open window (30s) the primary is probed (half-open) and closes on success.
    h.clock.advance(timedelta(seconds=31))
    r = await h.chat(h.keys["app"], HI)
    assert r.headers["x-keyladder-credential"] == "Gemini-Primary"
    trace = await h.trace(r.headers["x-request-id"])
    assert trace.decision["plan"]["candidates"][0]["probe"] is True
    async with h.maker() as db:
        row = (
            await db.execute(select(DeploymentHealth).where(DeploymentHealth.credential_id == primary))
        ).scalar_one()
        assert row.state == "closed" and row.consecutive_failures == 0
    assert await _served_by(h) == ["Gemini-Primary"]


async def test_falls_down_the_whole_ladder(ladder: Harness) -> None:
    h = ladder
    await h.set_credential("gemini", "Gemini-Primary", enabled=False)
    await h.set_credential("gemini", "Gemini-Secondary", enabled=False)
    assert await _served_by(h) == ["NVIDIA"]
    # A 5xx only trips that deployment: NVIDIA's second model is still a valid next candidate.
    h.queue("nvidia", "mock-text", {"behavior": "mock-500"})
    h.queue("nvidia", "mock-tools", {"behavior": "mock-500"})
    h.queue("openrouter", "mock-text", {"behavior": "mock-429"})
    # overrides may only lower max_attempts (4 > the preset's 3 is clamped), so use a deeper route
    r = await h.chat(h.keys["app"], {**HI, "keyladder": {"max_attempts": 4}})
    assert r.status_code == 502 and r.json()["error"]["code"] == "all_candidates_failed"
    await h.apply({"routes": [{"name": "deep", "config": {"version": 1, "max_attempts": 5}}]})
    h.queue("nvidia", "mock-text", {"behavior": "mock-500"})
    h.queue("nvidia", "mock-tools", {"behavior": "mock-500"})
    h.queue("openrouter", "mock-text", {"behavior": "mock-429"})
    h.clock.advance(timedelta(seconds=60))  # let the earlier cooldowns expire
    r = await h.chat(h.keys["app"], {**HI, "model": "deep"})
    assert r.status_code == 200, r.text
    assert r.headers["x-keyladder-credential"] == "Groq"
    assert r.headers["x-keyladder-attempts"] == "4"


async def test_round_robin_counter_is_persisted(ladder: Harness) -> None:
    h = ladder
    await h.apply(
        {
            "routes": [
                {
                    "name": "rr",
                    "config": {"version": 1, "strategy": "round_robin", "targets": [{"provider": "gemini"}]},
                }
            ]
        }
    )
    served = []
    for _ in range(4):
        r = await h.chat(h.keys["app"], {**HI, "model": "rr"})
        served.append(r.headers["x-keyladder-credential"])
    assert served == ["Gemini-Primary", "Gemini-Secondary", "Gemini-Primary", "Gemini-Secondary"]
