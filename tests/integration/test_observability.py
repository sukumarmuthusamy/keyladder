"""Observability (review M6): per-request upstream time and gateway overhead on traces and attempts,
p50/p95 latency per provider/model/deployment, and the metadata-only trace/audit exports (m11)."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select

from keyladder.api.admin.observability import percentile
from keyladder.db.models import AuditEvent
from keyladder.services.traces import AttemptRecord, split_timings
from tests.integration.harness import Harness

HI = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}


def _attempt(latency: int | None) -> AttemptRecord:
    from datetime import UTC, datetime

    return AttemptRecord(
        ordinal=1,
        deployment_id="d",
        provider_slug="p",
        model_id="m",
        upstream_model="m",
        credential_id="c",
        credential_name="c",
        started_at=datetime.now(UTC),
        latency_ms=latency,
    )


def test_split_timings_sums_attempts_and_never_goes_negative() -> None:
    assert split_timings(100, []) == (None, 100)  # nothing dispatched: all of it is gateway time
    assert split_timings(100, [_attempt(30), _attempt(None), _attempt(50)]) == (80, 20)
    assert split_timings(10, [_attempt(30)]) == (30, 0)


def test_percentile_is_nearest_rank() -> None:
    assert percentile([], 50) is None
    values = list(range(1, 101))
    assert percentile(values, 50) == 50
    assert percentile(values, 95) == 95
    assert percentile([7], 95) == 7
    assert percentile([5, 1, 3], 50) == 3


async def test_trace_and_attempts_record_upstream_time_and_overhead(ladder: Harness) -> None:
    h = ladder
    # 80 ms upstream delay; the bound is 60 because Windows clocks tick about every 16 ms
    h.queue("gemini", "mock-text", {"delay_ms": 80})
    r = await h.chat(h.keys["app"], HI)
    assert r.status_code == 200, r.text
    trace = await h.trace(r.headers["x-request-id"])
    assert trace.upstream_ms is not None and trace.upstream_ms >= 60
    assert trace.overhead_ms is not None and trace.overhead_ms >= 0
    assert trace.total_ms == trace.upstream_ms + trace.overhead_ms
    (attempt,) = await h.attempts(trace.id)
    assert attempt.latency_ms is not None and attempt.latency_ms >= 60
    assert attempt.overhead_ms is not None and 0 <= attempt.overhead_ms <= trace.overhead_ms
    admin = await h.admin()
    detail = (await admin.get(f"/admin/api/traces/{trace.id}")).json()
    assert detail["upstream_ms"] == trace.upstream_ms and detail["overhead_ms"] == trace.overhead_ms
    assert detail["attempts"][0]["overhead_ms"] == attempt.overhead_ms
    assert "captured_content" not in detail  # capture is off by default


async def test_fallback_upstream_time_is_the_sum_of_attempts(ladder: Harness) -> None:
    h = ladder
    h.queue("gemini", "mock-text", {"behavior": "mock-500", "delay_ms": 30})
    r = await h.chat(h.keys["app"], HI)
    assert r.status_code == 200
    trace = await h.trace(r.headers["x-request-id"])
    attempts = await h.attempts(trace.id)
    assert len(attempts) == 2
    assert trace.upstream_ms == sum(a.latency_ms or 0 for a in attempts)
    assert trace.total_ms == trace.upstream_ms + trace.overhead_ms


async def test_rejected_request_is_all_overhead(ladder: Harness) -> None:
    h = ladder
    r = await h.chat(h.keys["app"], {**HI, "model": "no-such-model"})
    assert r.status_code == 404
    trace = await h.trace(r.headers["x-request-id"])
    assert trace.upstream_ms is None and trace.overhead_ms == trace.total_ms


async def test_streaming_records_upstream_time(ladder: Harness) -> None:
    h = ladder
    r = await h.chat(h.keys["app"], {**HI, "stream": True})
    assert r.status_code == 200 and "[DONE]" in r.text
    await h.drain()
    trace = await h.trace(r.headers["x-request-id"])
    assert trace.status == "success" and trace.upstream_ms is not None
    assert trace.total_ms == trace.upstream_ms + trace.overhead_ms


async def test_latency_report_by_provider_model_and_deployment(ladder: Harness) -> None:
    h = ladder
    # 3 requests served by Gemini-Primary, then the Gemini credentials fail over to NVIDIA twice
    for _ in range(3):
        assert (await h.chat(h.keys["app"], HI)).status_code == 200
    await h.set_credential("gemini", "Gemini-Primary", enabled=False)
    await h.set_credential("gemini", "Gemini-Secondary", enabled=False)
    for _ in range(2):
        assert (await h.chat(h.keys["app"], HI)).status_code == 200
    assert (await h.chat(h.keys["app"], {**HI, "model": "nope"})).status_code == 404
    admin = await h.admin()
    r = await admin.get("/admin/api/usage/latency")
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["sample_size"] == 6 and out["truncated"] is False
    overall = out["overall"]
    assert overall["requests"] == 6 and overall["errors"] == 1
    assert overall["p50_ms"] is not None and overall["p95_ms"] >= overall["p50_ms"]
    assert overall["overhead_p50_ms"] is not None and overall["upstream_p95_ms"] is not None
    # busiest provider first
    assert [p["provider_slug"] for p in out["providers"]] == ["gemini", "nvidia"]
    assert [p["requests"] for p in out["providers"]] == [3, 2]
    assert {(m["provider_slug"], m["model"]) for m in out["models"]} == {
        ("gemini", "mock-text"),
        ("nvidia", "mock-text"),
    }
    deployments = {(d["provider_slug"], d["credential_name"], d["model"]): d for d in out["deployments"]}
    gp = deployments[("gemini", "Gemini-Primary", "mock-text")]
    assert gp["attempts"] == 3 and gp["successes"] == 3
    assert gp["upstream_p50_ms"] is not None and gp["overhead_p95_ms"] is not None
    assert deployments[("nvidia", "NVIDIA", "mock-text")]["attempts"] == 2


async def test_latency_report_window(ladder: Harness) -> None:
    h = ladder
    assert (await h.chat(h.keys["app"], HI)).status_code == 200
    h.clock.advance(timedelta(hours=25))
    assert (await h.chat(h.keys["app"], HI)).status_code == 200
    admin = await h.admin()
    assert (await admin.get("/admin/api/usage/latency")).json()["overall"]["requests"] == 1
    since = (h.clock.now() - timedelta(hours=48)).isoformat().replace("+00:00", "Z")
    wide = await admin.get(f"/admin/api/usage/latency?since={since}")
    assert wide.json()["overall"]["requests"] == 2
    bad = await admin.get("/admin/api/usage/latency?since=2026-01-01T00:00:00")
    assert bad.status_code == 400  # naive datetimes are refused


def _lines(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines() if line]


async def test_trace_export_is_jsonl_metadata_filtered_by_time(ladder: Harness) -> None:
    h = ladder
    first = await h.chat(h.keys["app"], HI)
    h.clock.advance(timedelta(hours=2))
    second = await h.chat(h.keys["app"], HI)
    admin = await h.admin()
    r = await admin.get("/admin/api/traces/export")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/x-ndjson")
    assert "attachment" in r.headers["content-disposition"]
    rows = _lines(r.text)
    assert [row["id"] for row in rows] == [second.headers["x-request-id"], first.headers["x-request-id"]]
    row = rows[0]
    assert row["attempts"] and row["decision"]["plan"]["route"] == "auto"
    assert {"upstream_ms", "overhead_ms", "total_ms"} <= set(row)
    assert "captured_content" not in row
    since = (h.clock.now() - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    recent = _lines((await admin.get(f"/admin/api/traces/export?since={since}")).text)
    assert [x["id"] for x in recent] == [second.headers["x-request-id"]]
    limited = _lines((await admin.get("/admin/api/traces/export?limit=1")).text)
    assert len(limited) == 1
    async with h.maker() as db:
        events = (
            (await db.execute(select(AuditEvent).where(AuditEvent.action == "trace.export"))).scalars().all()
        )
    assert len(events) == 3


async def test_audit_export_filters_by_time_and_action(ladder: Harness) -> None:
    h = ladder
    admin = await h.admin()
    h.clock.advance(timedelta(minutes=10))  # (less than the session's idle timeout)
    r = await admin.get("/admin/api/audit/export")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-ndjson")
    rows = _lines(r.text)
    assert rows and all({"id", "ts", "actor", "action", "details"} <= set(x) for x in rows)
    assert any(x["action"] == "owner.setup_initial" for x in rows)
    since = (h.clock.now() - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    recent = _lines((await admin.get(f"/admin/api/audit/export?since={since}")).text)
    # only the export events recorded after the clock moved
    assert recent and {x["action"] for x in recent} == {"audit.export"}
    only = _lines((await admin.get("/admin/api/audit/export?action=owner.")).text)
    assert only and all(x["action"].startswith("owner.") for x in only)


async def test_exports_require_the_owner_session(ladder: Harness) -> None:
    h = ladder
    for path in ("/admin/api/traces/export", "/admin/api/audit/export", "/admin/api/usage/latency"):
        assert (await h.client.get(path)).status_code == 401
        r = await h.client.get(path, headers={"authorization": f"Bearer {h.keys['app']}"})
        assert r.status_code == 401


def test_percentile_handles_rows_namespace() -> None:
    from keyladder.api.admin.observability import _stats

    rows = [
        SimpleNamespace(status="success", total_ms=10, upstream_ms=8, overhead_ms=2),
        SimpleNamespace(status="error", total_ms=50, upstream_ms=None, overhead_ms=50),
    ]
    stats = _stats(rows)
    assert stats["requests"] == 2 and stats["errors"] == 1
    assert stats["p50_ms"] == 10 and stats["overhead_p50_ms"] == 2  # rejected requests are not overhead


async def test_timings_latency_capture_and_purge_on_both_backends(hb: Harness) -> None:
    """The new columns, the trace_contents table (JSON on SQLite, JSONB on PostgreSQL) and the latency
    query on each backend."""
    from tests.integration.conftest import ladder_doc

    h = hb
    await h.apply(ladder_doc())
    token, _ = await h.create_key("app")
    await h.set_settings(content_capture=True)
    r = await h.chat(token, {"model": "auto", "messages": [{"role": "user", "content": f"hi {token}"}]})
    assert r.status_code == 200, r.text
    trace = await h.trace(r.headers["x-request-id"])
    assert trace.upstream_ms is not None and trace.total_ms == trace.upstream_ms + trace.overhead_ms
    admin = await h.admin()
    detail = (await admin.get(f"/admin/api/traces/{trace.id}")).json()
    assert token not in json.dumps(detail["captured_content"])
    latency = (await admin.get("/admin/api/usage/latency")).json()
    assert latency["overall"]["requests"] == 1 and latency["deployments"][0]["attempts"] == 1
    assert (await admin.post("/admin/api/content/purge")).json() == {"purged": 1}


def test_stats_leave_overhead_null_for_rows_traced_before_the_split() -> None:
    """Rows written before migration 0005 have no upstream/overhead split: their provider reports null
    overhead (the dashboard shows "n/a"), while rows with the split still count."""
    from keyladder.api.admin.observability import _stats

    legacy = [SimpleNamespace(status="success", total_ms=600, upstream_ms=None, overhead_ms=None)] * 3
    assert _stats(legacy)["overhead_p50_ms"] is None and _stats(legacy)["p50_ms"] == 600
    mixed = [*legacy, SimpleNamespace(status="success", total_ms=900, upstream_ms=889, overhead_ms=11)]
    assert _stats(mixed)["overhead_p50_ms"] == 11 and _stats(mixed)["overhead_p95_ms"] == 11
