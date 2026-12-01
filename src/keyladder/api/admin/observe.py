"""Read-only views: audit trail, request traces, usage summaries and limit status."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from keyladder.api.admin.common import CursorPage, OutModel, get_or_404
from keyladder.api.admin.decision_models import Decision, Requirements
from keyladder.api.deps import DB, Ctx, Principal
from keyladder.db.models import AuditEvent, Limit, RequestAttempt, RequestTrace, TraceContent
from keyladder.errors import invalid
from keyladder.quota.usage import GroupBy, grouped_usage, limit_status

router = APIRouter()

PageSize = Query(50, ge=1, le=200)


def _since_until(since: datetime | None, until: datetime | None) -> None:
    for value, name in ((since, "since"), (until, "until")):
        if value is not None and value.tzinfo is None:
            raise invalid(f"{name} must include a timezone (e.g. 2026-01-01T00:00:00Z)", param=name)
    if since is not None and until is not None and since >= until:
        raise invalid("since must be before until", param="since")


# --------------------------------------------------------------------------- audit


class AuditOut(OutModel):
    id: str
    ts: datetime
    actor: str
    action: str
    resource_type: str
    resource_id: str | None
    request_id: str | None
    source_ip_hash: str | None
    details: dict[str, Any]


@router.get("/audit", response_model=CursorPage[AuditOut], tags=["audit"])
async def list_audit(
    db: DB,
    _: Principal,
    limit: int = PageSize,
    cursor: str | None = Query(None, max_length=64, description="id of the last event of the previous page"),
    action: str | None = Query(None, max_length=64, description="exact action or prefix ending with '.'"),
    resource_type: str | None = Query(None, max_length=64),
    resource_id: str | None = Query(None, max_length=128),
    actor: str | None = Query(None, max_length=128),
    since: datetime | None = Query(None),
    until: datetime | None = Query(None),
) -> CursorPage[AuditOut]:
    _since_until(since, until)
    stmt = select(AuditEvent).order_by(AuditEvent.id.desc())
    if cursor:
        stmt = stmt.where(AuditEvent.id < cursor)
    if action:
        stmt = stmt.where(
            AuditEvent.action.startswith(action) if action.endswith(".") else AuditEvent.action == action
        )
    if resource_type:
        stmt = stmt.where(AuditEvent.resource_type == resource_type)
    if resource_id:
        stmt = stmt.where(AuditEvent.resource_id == resource_id)
    if actor:
        stmt = stmt.where(AuditEvent.actor == actor)
    if since:
        stmt = stmt.where(AuditEvent.ts >= since)
    if until:
        stmt = stmt.where(AuditEvent.ts < until)
    rows = list((await db.execute(stmt.limit(limit + 1))).scalars())
    more = len(rows) > limit
    rows = rows[:limit]
    return CursorPage(
        items=[AuditOut.model_validate(r) for r in rows], next_cursor=rows[-1].id if more else None
    )


# --------------------------------------------------------------------------- traces


class TraceSummary(OutModel):
    id: str
    client_request_id: str | None
    created_at: datetime
    finished_at: datetime | None
    project_id: str | None
    key_id: str | None
    endpoint: str
    requested_model: str | None
    route_name: str | None
    route_version: int | None
    strategy: str | None
    stream: bool
    status: str
    http_status: int | None
    error_code: str | None
    provider_slug: str | None
    model_id: str | None
    credential_id: str | None
    attempts_count: int
    first_byte_ms: int | None
    total_ms: int | None
    upstream_ms: int | None = Field(default=None, description="time spent in upstream calls")
    overhead_ms: int | None = Field(default=None, description="gateway overhead (total minus upstream)")
    input_tokens: int | None
    output_tokens: int | None
    cost_micro: int | None
    cost_confidence: str | None


class AttemptOut(OutModel):
    id: str
    ordinal: int
    provider_slug: str | None
    model_id: str | None
    credential_id: str | None
    started_at: datetime
    ended_at: datetime | None
    outcome: str
    error_class: str | None
    http_status: int | None
    latency_ms: int | None = Field(description="upstream time of this attempt")
    overhead_ms: int | None = Field(default=None, description="gateway time before dispatch")
    retry_after_s: float | None
    committed_stream: bool
    input_tokens: int | None
    output_tokens: int | None


class CapturedContentOut(OutModel):
    """Opt-in captured content (``content_capture``), scrubbed of known secrets; present only while kept."""

    created_at: datetime
    expires_at: datetime
    request_messages: list[Any] | None
    response_text: str | None
    truncated: bool


class TraceDetail(TraceSummary):
    requirements: Requirements | None
    decision: Decision | None
    retention_until: datetime | None
    attempts: list[AttemptOut] = []
    captured_content: CapturedContentOut | None = Field(
        default=None, description="only present when content capture stored content for this trace"
    )


@router.get("/traces", response_model=CursorPage[TraceSummary], tags=["traces"])
async def list_traces(
    db: DB,
    _: Principal,
    limit: int = PageSize,
    cursor: str | None = Query(None, max_length=64, description="id of the last trace of the previous page"),
    status: str | None = Query(None, max_length=16),
    project_id: str | None = Query(None),
    key_id: str | None = Query(None),
    provider: str | None = Query(None),
    model_id: str | None = Query(None),
    route_name: str | None = Query(None),
    since: datetime | None = Query(None),
    until: datetime | None = Query(None),
) -> CursorPage[TraceSummary]:
    _since_until(since, until)
    stmt = select(RequestTrace).order_by(RequestTrace.id.desc())
    if cursor:
        stmt = stmt.where(RequestTrace.id < cursor)
    filters = {
        RequestTrace.status: status,
        RequestTrace.project_id: project_id,
        RequestTrace.key_id: key_id,
        RequestTrace.provider_slug: provider,
        RequestTrace.model_id: model_id,
        RequestTrace.route_name: route_name,
    }
    for column, value in filters.items():
        if value is not None:
            stmt = stmt.where(column == value)
    if since:
        stmt = stmt.where(RequestTrace.created_at >= since)
    if until:
        stmt = stmt.where(RequestTrace.created_at < until)
    rows = list((await db.execute(stmt.limit(limit + 1))).scalars())
    more = len(rows) > limit
    rows = rows[:limit]
    return CursorPage(
        items=[TraceSummary.model_validate(r) for r in rows], next_cursor=rows[-1].id if more else None
    )


@router.get(
    "/traces/{request_id}", response_model=TraceDetail, response_model_exclude_unset=True, tags=["traces"]
)
async def get_trace(request_id: str, db: DB, _: Principal) -> TraceDetail:
    row = await get_or_404(db, RequestTrace, request_id, "trace")
    attempts = (
        await db.execute(
            select(RequestAttempt).where(RequestAttempt.request_id == row.id).order_by(RequestAttempt.ordinal)
        )
    ).scalars()
    detail = TraceDetail.model_validate(row)
    detail.attempts = [AttemptOut.model_validate(a) for a in attempts]
    content = await db.get(TraceContent, row.id)
    if content is not None:
        detail.captured_content = CapturedContentOut.model_validate(content)
    return detail


# --------------------------------------------------------------------------- usage


class UsageGroupOut(BaseModel):
    key: str | None
    by_state: dict[str, dict[str, int]]


class UsageSummaryOut(BaseModel):
    group_by: str | None
    since: datetime | None
    until: datetime | None
    groups: list[UsageGroupOut]


class AmountsOut(BaseModel):
    settled: int
    reserved: int
    uncertain: int
    effective: int


class LimitStatusOut(BaseModel):
    limit_id: str
    name: str
    scope_type: str
    scope_id: str | None
    metric: str
    window_kind: str
    cap: int
    reserve: int
    used: AmountsOut
    remaining_normal: int
    remaining_including_reserve: int
    window_start: datetime | None
    window_end: datetime | None
    next_reset: datetime | None
    state: Literal["ok", "reserve_only", "exhausted"]


@router.get("/usage/summary", response_model=UsageSummaryOut, tags=["usage"])
async def usage_summary(
    db: DB,
    _: Principal,
    group_by: GroupBy | None = Query(None),
    since: datetime | None = Query(None),
    until: datetime | None = Query(None),
) -> UsageSummaryOut:
    """Ledger totals grouped by a scope column, split by entry state (reserved / settled / released /
    uncertain) so estimates are never mixed with observed usage."""
    _since_until(since, until)
    groups = await grouped_usage(db, group_by=group_by, since=since, until=until)
    return UsageSummaryOut(
        group_by=group_by,
        since=since,
        until=until,
        groups=[UsageGroupOut(key=g.key, by_state=g.by_state) for g in groups],
    )


@router.get("/usage/limits", response_model=list[LimitStatusOut], tags=["usage"])
async def usage_limits(
    ctx: Ctx,
    db: DB,
    _: Principal,
    scope_type: str | None = Query(None),
    scope_id: str | None = Query(None),
    include_disabled: bool = Query(False),
) -> list[LimitStatusOut]:
    """Per-limit status in the current window: cap, reserve, used, remaining (normal / including reserve),
    and the next reset."""
    stmt = select(Limit).order_by(Limit.scope_type, Limit.name)
    if scope_type is not None:
        stmt = stmt.where(Limit.scope_type == scope_type)
    if scope_id is not None:
        stmt = stmt.where(Limit.scope_id == scope_id)
    if not include_disabled:
        stmt = stmt.where(Limit.enabled.is_(True))
    now = ctx.clock.now()
    out: list[LimitStatusOut] = []
    for row in (await db.execute(stmt)).scalars().all():
        st = await limit_status(db, row, now)
        out.append(
            LimitStatusOut(
                limit_id=st.limit_id,
                name=st.name,
                scope_type=st.scope_type,
                scope_id=st.scope_id,
                metric=st.metric,
                window_kind=st.window_kind,
                cap=st.cap,
                reserve=st.reserve,
                used=AmountsOut(
                    settled=st.usage.settled,
                    reserved=st.usage.reserved,
                    uncertain=st.usage.uncertain,
                    effective=st.usage.effective,
                ),
                remaining_normal=st.remaining_normal,
                remaining_including_reserve=st.remaining_including_reserve,
                window_start=st.window_start,
                window_end=st.window_end,
                next_reset=st.next_reset,
                state=st.state,
            )
        )
    return out
