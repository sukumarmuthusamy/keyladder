"""Latency metrics, trace/audit export and captured-content purge.

* ``GET /usage/latency``: p50/p95 of request latency, upstream time and gateway overhead over a window,
  overall, per provider, per model and per deployment (credential x model, from the attempts).
* ``GET /traces/export`` and ``GET /audit/export``: JSON Lines, metadata only (never captured content,
  prompts, responses or secrets), filtered by a time range. Each export is audited.
* ``POST /content/purge``: delete every captured-content row now (``content_capture``), audited.
"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from collections.abc import AsyncIterator, Iterable
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from keyladder.api.admin.observe import AttemptOut, AuditOut, TraceSummary, _since_until
from keyladder.api.deps import DB, Ctx, Principal
from keyladder.db.models import AuditEvent, Credential, ModelEntry, RequestAttempt, RequestTrace
from keyladder.db.tx import write_tx
from keyladder.services import content_capture
from keyladder.services.audit import record_audit

router = APIRouter()

#: most recent requests (and attempts) a latency report reads; ``truncated`` says when the cap was hit
MAX_LATENCY_SAMPLE = 50_000
DEFAULT_WINDOW = timedelta(hours=24)
EXPORT_BATCH = 500
MAX_EXPORT_ROWS = 100_000

# --------------------------------------------------------------------------- latency


def percentile(values: list[int], q: float) -> int | None:
    """Nearest-rank percentile (``q`` in 0..100) of ``values``; ``None`` when empty."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(q / 100 * len(ordered)))
    return ordered[rank - 1]


class LatencyStats(BaseModel):
    requests: int = Field(description="requests in the window (all outcomes)")
    errors: int = Field(description="requests that did not succeed")
    p50_ms: int | None = Field(description="total latency of successful requests, median")
    p95_ms: int | None
    upstream_p50_ms: int | None = Field(description="time in upstream calls (requests that reached one)")
    upstream_p95_ms: int | None
    overhead_p50_ms: int | None = Field(description="gateway overhead: total minus upstream time")
    overhead_p95_ms: int | None


class ProviderLatency(LatencyStats):
    provider_slug: str


class ModelLatency(LatencyStats):
    provider_slug: str
    model_id: str = Field(description="registry id (models.id)")
    model: str | None = Field(description="the provider's model identifier")


class DeploymentLatency(BaseModel):
    provider_slug: str | None
    credential_id: str | None
    credential_name: str | None
    model_id: str | None
    model: str | None
    attempts: int
    successes: int
    upstream_p50_ms: int | None
    upstream_p95_ms: int | None
    overhead_p50_ms: int | None = Field(description="gateway time before dispatch (admission, decrypt, ...)")
    overhead_p95_ms: int | None


class LatencyReport(BaseModel):
    since: datetime
    until: datetime
    sample_size: int
    truncated: bool = Field(description=f"true when more than {MAX_LATENCY_SAMPLE} requests were in range")
    overall: LatencyStats
    providers: list[ProviderLatency] = Field(description="sorted by request count, busiest first")
    models: list[ModelLatency]
    deployments: list[DeploymentLatency]


def _stats(rows: Iterable[Any]) -> dict[str, Any]:
    rows = list(rows)
    ok = [r.total_ms for r in rows if r.status == "success" and r.total_ms is not None]
    upstream = [r.upstream_ms for r in rows if r.upstream_ms is not None]
    overhead = [r.overhead_ms for r in rows if r.upstream_ms is not None and r.overhead_ms is not None]
    return {
        "requests": len(rows),
        "errors": sum(1 for r in rows if r.status != "success"),
        "p50_ms": percentile(ok, 50),
        "p95_ms": percentile(ok, 95),
        "upstream_p50_ms": percentile(upstream, 50),
        "upstream_p95_ms": percentile(upstream, 95),
        "overhead_p50_ms": percentile(overhead, 50),
        "overhead_p95_ms": percentile(overhead, 95),
    }


@router.get("/usage/latency", response_model=LatencyReport, tags=["usage"])
async def usage_latency(
    ctx: Ctx,
    db: DB,
    _: Principal,
    since: datetime | None = Query(None, description="default: 24 hours before `until`"),
    until: datetime | None = Query(None, description="default: now"),
) -> LatencyReport:
    """Latency percentiles (nearest rank) from the request traces in the window: total latency of successful
    requests, time spent upstream and the gateway's own overhead, overall and per provider, model and
    deployment (credential x model, from the individual attempts). Rejected requests count in ``requests``
    and ``errors`` only."""
    _since_until(since, until)
    explicit_until = until is not None
    until = until or ctx.clock.now()
    since = since or until - DEFAULT_WINDOW
    _since_until(since, until)  # an explicit `since` in the future
    cols = (
        RequestTrace.created_at,
        RequestTrace.status,
        RequestTrace.provider_slug,
        RequestTrace.model_id,
        RequestTrace.total_ms,
        RequestTrace.upstream_ms,
        RequestTrace.overhead_ms,
    )
    window = [RequestTrace.created_at >= since]
    if explicit_until:  # default: up to now, inclusive
        window.append(RequestTrace.created_at < until)
    rows = list(
        (
            await db.execute(
                select(*cols)
                .where(*window)
                .order_by(RequestTrace.created_at.desc())
                .limit(MAX_LATENCY_SAMPLE + 1)
            )
        ).all()
    )
    truncated = len(rows) > MAX_LATENCY_SAMPLE
    rows = rows[:MAX_LATENCY_SAMPLE]
    oldest = rows[-1].created_at if truncated and rows else None

    by_provider: dict[str, list[Any]] = defaultdict(list)
    by_model: dict[tuple[str, str], list[Any]] = defaultdict(list)
    for r in rows:
        if r.provider_slug is not None:
            by_provider[r.provider_slug].append(r)
            if r.model_id is not None:
                by_model[(r.provider_slug, r.model_id)].append(r)

    attempt_stmt = (
        select(
            RequestAttempt.provider_slug,
            RequestAttempt.credential_id,
            RequestAttempt.model_id,
            RequestAttempt.outcome,
            RequestAttempt.latency_ms,
            RequestAttempt.overhead_ms,
        )
        .join(RequestTrace, RequestTrace.id == RequestAttempt.request_id)
        .where(*window)
    )
    if oldest is not None:
        attempt_stmt = attempt_stmt.where(RequestTrace.created_at >= oldest)
    attempts = list((await db.execute(attempt_stmt.limit(MAX_LATENCY_SAMPLE * 2))).all())
    by_deployment: dict[tuple[str | None, str | None, str | None], list[Any]] = defaultdict(list)
    for a in attempts:
        by_deployment[(a.provider_slug, a.credential_id, a.model_id)].append(a)

    model_ids = {m for (_, m) in by_model} | {k[2] for k in by_deployment if k[2]}
    cred_ids = {k[1] for k in by_deployment if k[1]}
    model_names: dict[str, str] = {}
    if model_ids:
        stmt = select(ModelEntry.id, ModelEntry.model_id).where(ModelEntry.id.in_(model_ids))
        model_names = {row.id: row.model_id for row in (await db.execute(stmt)).all()}
    cred_names: dict[str, str] = {}
    if cred_ids:
        stmt2 = select(Credential.id, Credential.name).where(Credential.id.in_(cred_ids))
        cred_names = {row.id: row.name for row in (await db.execute(stmt2)).all()}

    providers = sorted(
        (ProviderLatency(provider_slug=slug, **_stats(group)) for slug, group in by_provider.items()),
        key=lambda p: (-p.requests, p.provider_slug),
    )
    models = sorted(
        (
            ModelLatency(provider_slug=slug, model_id=mid, model=model_names.get(mid), **_stats(group))
            for (slug, mid), group in by_model.items()
        ),
        key=lambda m: (-m.requests, m.provider_slug, m.model or m.model_id),
    )
    deployments: list[DeploymentLatency] = []
    for (slug, cid, mid), group in by_deployment.items():
        upstream = [a.latency_ms for a in group if a.latency_ms is not None]
        overhead = [a.overhead_ms for a in group if a.overhead_ms is not None]
        deployments.append(
            DeploymentLatency(
                provider_slug=slug,
                credential_id=cid,
                credential_name=cred_names.get(cid) if cid else None,
                model_id=mid,
                model=model_names.get(mid) if mid else None,
                attempts=len(group),
                successes=sum(1 for a in group if a.outcome == "success"),
                upstream_p50_ms=percentile(upstream, 50),
                upstream_p95_ms=percentile(upstream, 95),
                overhead_p50_ms=percentile(overhead, 50),
                overhead_p95_ms=percentile(overhead, 95),
            )
        )
    deployments.sort(
        key=lambda d: (-d.attempts, d.provider_slug or "", d.credential_name or "", d.model or "")
    )
    return LatencyReport(
        since=since,
        until=until,
        sample_size=len(rows),
        truncated=truncated,
        overall=LatencyStats(**_stats(rows)),
        providers=providers,
        models=models,
        deployments=deployments,
    )


# --------------------------------------------------------------------------- exports


class TraceExportRow(TraceSummary):
    """One line of a trace export: the trace's metadata and attempts. Captured content is never included."""

    retention_until: datetime | None = None
    requirements: dict[str, Any] | None = None
    decision: dict[str, Any] | None = None
    attempts: list[AttemptOut] = []


def _jsonl_response(lines: AsyncIterator[bytes], kind: str, now: datetime) -> StreamingResponse:
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    return StreamingResponse(
        lines,
        media_type="application/x-ndjson",
        headers={
            "content-disposition": f'attachment; filename="keyladder-{kind}-{stamp}.jsonl"',
            "cache-control": "no-store",
        },
    )


def _line(model: BaseModel) -> bytes:
    return (
        json.dumps(model.model_dump(mode="json"), separators=(",", ":"), ensure_ascii=False) + "\n"
    ).encode()


def _range(since: datetime | None, until: datetime | None) -> dict[str, str | None]:
    return {
        "since": since.isoformat() if since else None,
        "until": until.isoformat() if until else None,
    }


@router.get(
    "/traces/export",
    tags=["traces"],
    response_class=StreamingResponse,
    responses={
        200: {"content": {"application/x-ndjson": {}}, "description": "JSON Lines, one trace per line"}
    },
)
async def export_traces(
    ctx: Ctx,
    db: DB,
    owner: Principal,
    since: datetime | None = Query(None),
    until: datetime | None = Query(None),
    status: str | None = Query(None, max_length=16),
    project_id: str | None = Query(None, max_length=64),
    limit: int = Query(MAX_EXPORT_ROWS, ge=1, le=MAX_EXPORT_ROWS),
) -> StreamingResponse:
    """Traces in ``[since, until)`` (newest first) as JSON Lines: the metadata of each trace (routing
    decision, attempts, usage, timings). Never prompts, responses, captured content or secrets."""
    _since_until(since, until)
    async with write_tx(db):
        await record_audit(
            db,
            owner.actor,
            "trace.export",
            "trace",
            None,
            clock=ctx.clock,
            details={**_range(since, until), "status": status, "project_id": project_id, "limit": limit},
        )
    maker = ctx.sessionmaker

    async def lines() -> AsyncIterator[bytes]:
        cursor: str | None = None
        sent = 0
        while sent < limit:
            async with maker() as s:
                stmt = select(RequestTrace).order_by(RequestTrace.id.desc())
                if cursor is not None:
                    stmt = stmt.where(RequestTrace.id < cursor)
                if since is not None:
                    stmt = stmt.where(RequestTrace.created_at >= since)
                if until is not None:
                    stmt = stmt.where(RequestTrace.created_at < until)
                if status is not None:
                    stmt = stmt.where(RequestTrace.status == status)
                if project_id is not None:
                    stmt = stmt.where(RequestTrace.project_id == project_id)
                batch = list((await s.execute(stmt.limit(min(EXPORT_BATCH, limit - sent)))).scalars())
                if not batch:
                    return
                ids = [t.id for t in batch]
                attempts: dict[str, list[AttemptOut]] = defaultdict(list)
                rows = await s.execute(
                    select(RequestAttempt)
                    .where(RequestAttempt.request_id.in_(ids))
                    .order_by(RequestAttempt.request_id, RequestAttempt.ordinal)
                )
                for a in rows.scalars():
                    attempts[a.request_id].append(AttemptOut.model_validate(a))
                chunk = b"".join(
                    _line(TraceExportRow.model_validate(t).model_copy(update={"attempts": attempts[t.id]}))
                    for t in batch
                )
            yield chunk
            sent += len(batch)
            cursor = batch[-1].id

    return _jsonl_response(lines(), "traces", ctx.clock.now())


@router.get(
    "/audit/export",
    tags=["audit"],
    response_class=StreamingResponse,
    responses={
        200: {"content": {"application/x-ndjson": {}}, "description": "JSON Lines, one event per line"}
    },
)
async def export_audit(
    ctx: Ctx,
    db: DB,
    owner: Principal,
    since: datetime | None = Query(None),
    until: datetime | None = Query(None),
    action: str | None = Query(None, max_length=64, description="exact action or prefix ending with '.'"),
    limit: int = Query(MAX_EXPORT_ROWS, ge=1, le=MAX_EXPORT_ROWS),
) -> StreamingResponse:
    """Audit events in ``[since, until)`` (newest first) as JSON Lines. Audit details are metadata by
    construction (``services/audit.py`` refuses secret-looking values)."""
    _since_until(since, until)
    async with write_tx(db):
        await record_audit(
            db,
            owner.actor,
            "audit.export",
            "audit",
            None,
            clock=ctx.clock,
            details={**_range(since, until), "action": action, "limit": limit},
        )
    maker = ctx.sessionmaker

    async def lines() -> AsyncIterator[bytes]:
        cursor: str | None = None
        sent = 0
        while sent < limit:
            async with maker() as s:
                stmt = select(AuditEvent).order_by(AuditEvent.id.desc())
                if cursor is not None:
                    stmt = stmt.where(AuditEvent.id < cursor)
                if since is not None:
                    stmt = stmt.where(AuditEvent.ts >= since)
                if until is not None:
                    stmt = stmt.where(AuditEvent.ts < until)
                if action:
                    stmt = stmt.where(
                        AuditEvent.action.startswith(action)
                        if action.endswith(".")
                        else AuditEvent.action == action
                    )
                batch = list((await s.execute(stmt.limit(min(EXPORT_BATCH, limit - sent)))).scalars())
                if not batch:
                    return
                chunk = b"".join(_line(AuditOut.model_validate(e)) for e in batch)
            yield chunk
            sent += len(batch)
            cursor = batch[-1].id

    return _jsonl_response(lines(), "audit", ctx.clock.now())


# --------------------------------------------------------------------------- captured content


class PurgeOut(BaseModel):
    purged: int


@router.post("/content/purge", response_model=PurgeOut, tags=["settings"])
async def purge_content(ctx: Ctx, db: DB, owner: Principal) -> PurgeOut:
    """Delete every captured-content row now (traces keep their metadata). Audited as ``content.purge``."""
    async with write_tx(db):
        purged = await content_capture.purge_all(db)
        await record_audit(
            db,
            owner.actor,
            "content.purge",
            "trace_content",
            None,
            clock=ctx.clock,
            details={"purged": purged},
        )
    return PurgeOut(purged=purged)
