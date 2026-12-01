"""Crash recovery (reconciler), uncertain rows, owner resolution, deadlines, attempt caps, Retry-After."""

from __future__ import annotations

import time
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select

from keyladder.db.models import AuditEvent, DeploymentHealth, UsageEntry
from keyladder.db.tx import write_tx
from keyladder.ids import new_ulid
from keyladder.mock_upstream.server import MockConfig
from keyladder.services.reconciler import reconcile_once
from tests.integration.conftest import ladder_doc
from tests.integration.harness import Harness, harness

HI = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}


async def _row(h: Harness, *, dispatched: bool, lease_s: int, provider: str = "gemini", **kw: Any) -> str:
    now = h.clock.now()
    cred = await h.credential_id("gemini", "Gemini-Primary")
    async with h.maker() as db, write_tx(db):
        row = UsageEntry(
            id=new_ulid(),
            request_id="req_crashed",
            attempt_no=1,
            kind="attempt",
            state="reserved",
            created_at=now,
            dispatched_at=now if dispatched else None,
            lease_expires_at=now + timedelta(seconds=lease_s),
            provider_slug=provider,
            credential_id=cred,
            reserved_requests=1,
            reserved_input_tokens=10,
            reserved_output_tokens=100,
            usage_confidence="unknown",
            **kw,
        )
        db.add(row)
    return row.id


async def test_reconciler_releases_undispatched_and_marks_dispatched_uncertain(ladder: Harness) -> None:
    h = ladder
    undispatched = await _row(h, dispatched=False, lease_s=60)
    in_flight = await _row(h, dispatched=True, lease_s=60)
    fresh = await _row(h, dispatched=True, lease_s=3600)
    report = await reconcile_once(h.maker, h.clock)
    assert (report.released, report.uncertain) == (0, 0)  # leases not expired yet
    h.clock.advance(timedelta(seconds=61))
    report = await reconcile_once(h.maker, h.clock)
    assert (report.released, report.uncertain) == (1, 1)
    states = {r.id: r.state for r in await h.ledger()}
    assert states[undispatched] == "released"
    assert states[in_flight] == "uncertain"
    assert states[fresh] == "reserved"


async def test_uncertain_rows_still_count_toward_limits_until_resolved(ladder: Harness) -> None:
    h = ladder
    await h.apply(
        {
            "limits": [
                {
                    "name": "two",
                    "scope_type": "provider",
                    "scope": "gemini",
                    "metric": "requests",
                    "window_kind": "day",
                    "cap": 2,
                },
            ]
        }
    )
    await h.set_credential("nvidia", "NVIDIA", enabled=False)
    await h.set_credential("openrouter", "OpenRouter", enabled=False)
    await h.set_credential("groq", "Groq", enabled=False)
    a = await _row(h, dispatched=True, lease_s=1)
    await _row(h, dispatched=True, lease_s=1)
    h.clock.advance(timedelta(seconds=2))
    await reconcile_once(h.maker, h.clock)
    r = await h.chat(h.keys["app"], HI)
    assert r.status_code == 429 and r.json()["error"]["code"] == "quota_exhausted"  # 2 uncertain = cap
    # The owner resolves one uncertain row (release) through the admin API: capacity comes back.
    admin = await h.admin()
    listed = await admin.get("/admin/api/ledger/uncertain")
    assert listed.status_code == 200 and len(listed.json()) == 2
    res = await admin.post(f"/admin/api/ledger/{a}/resolve", json={"action": "release", "note": "not billed"})
    assert res.status_code == 200, res.text
    assert res.json()["state"] == "released"
    r = await h.chat(h.keys["app"], HI)
    assert r.status_code == 200
    async with h.maker() as db:
        audit = (
            (await db.execute(select(AuditEvent).where(AuditEvent.action == "ledger.resolve")))
            .scalars()
            .all()
        )
        assert len(audit) == 1 and audit[0].resource_id == a


async def test_deadline_bounds_a_slow_upstream(data_dir: Path, setup_capture: Any) -> None:
    async with harness(data_dir, mock_config=MockConfig(slow_ms=5000, timeout_ms=5000)) as h:
        await h.apply(ladder_doc())
        await h.apply(
            {"routes": [{"name": "quick", "config": {"version": 1, "deadline_ms": 400, "max_attempts": 3}}]}
        )
        token, _ = await h.create_key("app")
        h.queue("gemini", "mock-text", {"behavior": "mock-slow"})
        t0 = time.monotonic()
        r = await h.chat(token, {**HI, "model": "quick"})
        elapsed = time.monotonic() - t0
        # the upstream would take 5 s; the 400 ms deadline must cut it well short (headroom for loaded CI)
        assert elapsed < 4.0, elapsed
        assert r.status_code == 504, r.text
        # read timeout after dispatch: not retried elsewhere, ledger marked uncertain (may have been billed)
        assert r.json()["error"]["code"] in ("upstream_timeout", "deadline_exceeded")
        assert h.upstream_requests("nvidia") == []
        rows = await h.ledger()
        assert len(rows) == 1 and rows[0].state == "uncertain"


async def test_max_attempts_is_honoured(ladder: Harness) -> None:
    h = ladder
    await h.apply({"routes": [{"name": "two", "config": {"version": 1, "max_attempts": 2}}]})
    for p in ("gemini",):
        h.queue(p, "mock-text", {"behavior": "mock-500"}, {"behavior": "mock-500"})
    r = await h.chat(h.keys["app"], {**HI, "model": "two"})
    assert r.status_code == 502 and r.headers["x-keyladder-attempts"] == "2"
    assert len(h.upstream_requests("gemini")) == 2 and h.upstream_requests("nvidia") == []
    # request-level override can only lower it
    h.queue("gemini", "mock-text", {"behavior": "mock-500"})
    r = await h.chat(h.keys["app"], {**HI, "keyladder": {"max_attempts": 1}})
    assert r.headers["x-keyladder-attempts"] == "1"


async def test_retry_after_is_honoured_without_sleeping(ladder: Harness) -> None:
    h = ladder
    await h.apply(
        {"routes": [{"name": "gem", "config": {"version": 1, "targets": [{"provider": "gemini"}]}}]}
    )
    h.queue(
        "gemini",
        "mock-text",
        {
            "status": 429,
            "json": {"error": {"message": "slow down", "type": "requests"}},
            "headers": {"retry-after": "30"},
        },
        {
            "status": 429,
            "json": {"error": {"message": "slow down", "type": "requests"}},
            "headers": {"retry-after": "12"},
        },
    )
    t0 = time.monotonic()
    r = await h.chat(h.keys["app"], {**HI, "model": "gem"})
    assert time.monotonic() - t0 < 5.0  # never slept for the 12 s or 30 s Retry-After (slack for busy CI)
    assert r.status_code == 429 and r.json()["error"]["code"] == "rate_limited"
    assert r.headers["retry-after"] == "12"  # the earliest any candidate frees up
    async with h.maker() as db:
        rows = list((await db.execute(select(DeploymentHealth))).scalars())
    cooldowns = sorted(
        round((row.cooldown_until - h.clock.now()).total_seconds()) for row in rows if row.cooldown_until
    )
    assert cooldowns == [12, 30]
    # while both are cooling down, the request is refused without any upstream call
    h.reset_upstreams()
    r = await h.chat(h.keys["app"], {**HI, "model": "gem"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "no_eligible_candidates"
    assert int(r.headers["retry-after"]) == 12
    assert h.upstream_requests("gemini") == []


async def test_reconciler_prunes_traces_and_audit_by_retention(ladder: Harness) -> None:
    h = ladder
    r = await h.chat(h.keys["app"], HI)
    rid = r.headers["x-request-id"]
    assert (await h.trace(rid)).retention_until is not None
    async with h.maker() as db, write_tx(db):
        db.add(
            AuditEvent(id=new_ulid(), ts=h.clock.now(), actor="system", action="test.old", resource_type="x")
        )
    h.clock.advance(timedelta(days=15))  # trace retention default: 14 days
    report = await reconcile_once(h.maker, h.clock)
    assert report.traces_pruned == 1 and report.audit_pruned == 0
    assert await h.traces() == [] and len(await h.ledger()) == 1  # the ledger is never pruned
    h.clock.advance(timedelta(days=80))  # audit retention default: 90 days
    report = await reconcile_once(h.maker, h.clock)
    assert report.audit_pruned >= 1
