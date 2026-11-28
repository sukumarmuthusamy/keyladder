"""Evaluation lab (``/admin/api/evals``): list scenarios, start synthetic runs, read and compare results.

Runs execute in-process as background tasks. Every scenario runs against its own throwaway gateway (a
temporary SQLite database, a throwaway master key and the scripted in-process mock upstream), so a run
never reads or writes this gateway's providers, credentials, ledger or traces and never calls a real
provider. Only the ``eval_runs`` row (status, summary and the redacted report) is stored here.

Hard limits keep a run from exhausting the machine: at most :data:`MAX_CONCURRENT_RUNS` runs at a time,
at most :data:`MAX_SCENARIOS_PER_RUN` scenarios, and at most :data:`MAX_CLIENT_REQUESTS_PER_RUN` simulated
client requests in total (concurrency included, times the number of passes).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from keyladder.api.admin.common import LimitParam, OffsetParam, Ok, Page, StrictModel, get_or_404, paginate
from keyladder.api.deps import DB, Ctx, Principal
from keyladder.db.models import EvalRun
from keyladder.db.tx import write_tx
from keyladder.errors import ErrorCode, GatewayError, conflict, invalid
from keyladder.ids import new_ulid
from keyladder.services.audit import record_audit

router = APIRouter(prefix="/evals", tags=["evals"])
log = logging.getLogger("keyladder.evals")

MAX_CONCURRENT_RUNS = 1
MAX_SCENARIOS_PER_RUN = 100
MAX_CLIENT_REQUESTS_PER_RUN = 2_000
ACTIVE_STATES = ("queued", "running")
RunStatus = Literal["queued", "running", "passed", "failed", "error", "cancelled"]


@dataclass
class _Handle:
    task: asyncio.Task[None] | None = None
    stop: bool = False
    done: list[dict[str, Any]] = field(default_factory=list)


def _registry(request: Request) -> dict[str, _Handle]:
    reg = getattr(request.app.state, "eval_runs", None)
    if reg is None:
        reg = {}
        request.app.state.eval_runs = reg
    return reg


def _suite_dir(request: Request) -> Path:
    override = getattr(request.app.state, "eval_suite_dir", None)
    if isinstance(override, Path):
        return override
    from keyladder.evals.loader import default_suite_dir

    return default_suite_dir()


def _load(request: Request) -> tuple[str, list[Any]]:
    from keyladder.evals.loader import ScenarioError, load_suite

    root = _suite_dir(request)
    if not root.exists():
        return root.name, []
    try:
        return root.name, load_suite(root)
    except ScenarioError as exc:
        raise GatewayError(
            ErrorCode.invalid_request, f"the scenario suite is invalid: {str(exc)[:500]}", 500
        ) from None


# --------------------------------------------------------------------------- models


class ScenarioOut(BaseModel):
    id: str
    version: int
    category: str
    title: str
    description: str
    tags: list[str]
    slow: bool
    requests: int
    max_concurrency: int
    digest: str


class ScenarioList(BaseModel):
    suite: str
    available: bool = Field(
        description="false when no scenario directory is available (e.g. a wheel install)"
    )
    items: list[ScenarioOut]


class PolicyVariantIn(StrictModel):
    name: str = Field(min_length=1, max_length=64)
    description: str = Field(default="", max_length=500)
    route_overrides: dict[str, Any] = Field(default_factory=dict)
    routes: list[dict[str, Any]] = Field(default_factory=list, max_length=50)
    settings: dict[str, Any] = Field(default_factory=dict)


class RunCreate(StrictModel):
    scenario_ids: list[str] | None = Field(
        default=None,
        max_length=MAX_SCENARIOS_PER_RUN,
        description="ids, id prefixes or categories; null = all",
    )
    include_slow: bool = False
    check_reproducibility: bool = Field(default=False, description="replay the suite and compare")
    compare_policy: PolicyVariantIn | None = Field(
        default=None, description="policy variant B for an A/B run"
    )
    label: str = Field(default="", max_length=200)


class RunProgress(BaseModel):
    done: int
    total: int
    passes: int = Field(description="number of suite passes (1, +1 replay, +1 policy variant)")
    results: list[dict[str, Any]] = Field(
        description="per finished scenario: id, version, verdict, failed checks"
    )


class RunSummary(BaseModel):
    id: str
    status: RunStatus
    created_at: datetime
    finished_at: datetime | None
    label: str
    config_hash: str | None
    scenario_ids: list[str]
    include_slow: bool
    check_reproducibility: bool
    compare_policy: str | None
    progress: RunProgress
    verdict: Literal["pass", "fail"] | None
    scenarios: dict[str, int] | None
    checks: dict[str, int] | None
    error: str | None


class RunDetail(RunSummary):
    gates: list[dict[str, Any]] | None
    report: dict[str, Any] | None = Field(description="the full redacted JSON report once finished")


def _summary(row: EvalRun, reg: dict[str, _Handle]) -> dict[str, Any]:
    cfg = row.config or {}
    summ = row.summary or {}
    status = row.status
    handle = reg.get(row.id)
    progress = cfg.get("progress") or {}
    results = (
        list(handle.done) if handle is not None and status in ACTIVE_STATES else progress.get("results", [])
    )
    return {
        "id": row.id,
        "status": status,
        "created_at": row.created_at,
        "finished_at": row.finished_at,
        "label": cfg.get("label", ""),
        "config_hash": None if row.suite_version == "pending" else row.suite_version,
        "scenario_ids": cfg.get("scenario_ids", []),
        "include_slow": bool(cfg.get("include_slow")),
        "check_reproducibility": bool(cfg.get("check_reproducibility")),
        "compare_policy": (cfg.get("compare_policy") or {}).get("name"),
        "progress": {
            "done": len(results),
            "total": int(cfg.get("total", 0)),
            "passes": int(cfg.get("passes", 1)),
            "results": results,
        },
        "verdict": summ.get("verdict"),
        "scenarios": summ.get("scenarios"),
        "checks": summ.get("checks"),
        "error": summ.get("error"),
    }


async def _sweep_orphans(db: Any, reg: dict[str, _Handle], now: datetime) -> None:
    """Rows left queued/running by a previous process (or a crashed task) are marked as errors."""
    rows = (await db.execute(select(EvalRun).where(EvalRun.status.in_(ACTIVE_STATES)))).scalars().all()
    stale = []
    for r in rows:
        task = reg[r.id].task if r.id in reg else None
        if r.id not in reg or (task is not None and task.done()):
            stale.append(r.id)
    await db.rollback()
    if not stale:
        return
    async with write_tx(db):
        for rid in stale:
            row = await db.get(EvalRun, rid)
            if row is not None and row.status in ACTIVE_STATES:
                row.status = "error"
                row.finished_at = now
                row.summary = {
                    **(row.summary or {}),
                    "error": "interrupted (the server restarted or the task died)",
                }


# --------------------------------------------------------------------------- endpoints


@router.get("/scenarios", response_model=ScenarioList)
async def list_scenarios(request: Request, _: Principal) -> ScenarioList:
    """Scenarios available to run, with metadata (from the server's ``evals/scenarios`` directory)."""
    label, scenarios = _load(request)
    items = [
        ScenarioOut(
            id=s.scenario.id,
            version=s.scenario.version,
            category=s.scenario.category,
            title=s.scenario.title,
            description=s.scenario.description,
            tags=list(s.scenario.tags),
            slow=s.scenario.slow,
            requests=len(s.scenario.requests),
            max_concurrency=max(r.concurrency for r in s.scenario.requests),
            digest=s.digest,
        )
        for s in scenarios
    ]
    return ScenarioList(suite=label, available=bool(items), items=items)


@router.post("/runs", response_model=RunSummary, status_code=202)
async def start_run(
    body: RunCreate, request: Request, ctx: Ctx, db: DB, principal: Principal
) -> dict[str, Any]:
    """Start a synthetic run in the background (isolated gateways, scripted mock upstream only)."""
    from keyladder.evals.api import select as select_scenarios
    from keyladder.evals.schema import PolicyVariant

    reg = _registry(request)
    await _sweep_orphans(db, reg, ctx.clock.now())
    active = [h for h in reg.values() if h.task is not None and not h.task.done()]
    if len(active) >= MAX_CONCURRENT_RUNS:
        raise conflict(f"an evaluation run is already in progress (at most {MAX_CONCURRENT_RUNS} at a time)")
    _, scenarios = _load(request)
    chosen = select_scenarios(scenarios, body.scenario_ids)
    if not chosen:
        raise invalid("no scenario matches scenario_ids", param="scenario_ids")
    chosen_run = list(chosen) if body.include_slow else [s for s in chosen if not s.scenario.slow]
    if len(chosen) > MAX_SCENARIOS_PER_RUN:
        raise invalid(f"at most {MAX_SCENARIOS_PER_RUN} scenarios per run", param="scenario_ids")
    variant = None
    if body.compare_policy is not None:
        try:
            variant = PolicyVariant.model_validate(body.compare_policy.model_dump())
        except ValueError as exc:
            raise invalid(f"invalid compare_policy: {str(exc)[:300]}", param="compare_policy") from None
    passes = 1 + int(body.check_reproducibility) + int(variant is not None)
    load = passes * sum(r.concurrency for s in chosen_run for r in s.scenario.requests)
    if load > MAX_CLIENT_REQUESTS_PER_RUN:
        raise invalid(
            f"this run would send {load} simulated client requests (limit {MAX_CLIENT_REQUESTS_PER_RUN}); "
            "select fewer scenarios or drop slow/replay/variant passes",
            param="scenario_ids",
        )
    now = ctx.clock.now()
    run_id = new_ulid(ctx.clock)
    config = {
        "scenario_ids": [s.scenario.id for s in chosen],
        "include_slow": body.include_slow,
        "check_reproducibility": body.check_reproducibility,
        "compare_policy": variant.model_dump(mode="json") if variant is not None else None,
        "label": body.label,
        "total": len(chosen),
        "passes": passes,
        "requested_by": principal.actor.name,
    }
    async with write_tx(db):
        row = EvalRun(
            id=run_id, created_at=now, status="queued", suite_version="pending", config=config, summary=None
        )
        db.add(row)
        await record_audit(
            db,
            principal.actor,
            "eval.run.start",
            "eval_run",
            run_id,
            clock=ctx.clock,
            details={"scenarios": len(chosen), "passes": passes},
        )
    handle = _Handle()
    reg[run_id] = handle
    handle.task = asyncio.create_task(
        _execute(ctx, run_id, chosen, body, variant, handle), name=f"eval-run-{run_id}"
    )
    await db.refresh(row)
    return _summary(row, reg)


async def _execute(
    ctx: Any, run_id: str, chosen: list[Any], body: RunCreate, variant: Any, handle: _Handle
) -> None:
    from keyladder.evals.api import EvalRequest, execute
    from keyladder.evals.results import ScenarioResult

    async def set_status(status: str, **fields: Any) -> None:
        async with ctx.sessionmaker() as db, write_tx(db):
            row = await db.get(EvalRun, run_id)
            if row is None:
                return
            row.status = status
            for k, v in fields.items():
                setattr(row, k, v)

    def on_result(res: ScenarioResult) -> None:
        handle.done.append(
            {
                "id": res.id,
                "version": res.version,
                "verdict": res.verdict,
                "failed_checks": len(res.failed_checks),
            }
        )

    try:
        await set_status("running")
        doc = await execute(
            EvalRequest(
                chosen,
                include_slow=body.include_slow,
                check_reproducibility=body.check_reproducibility,
                compare_policy=variant,
                suite_label="evals/scenarios",
                on_result=on_result,
                should_stop=lambda: handle.stop,
            )
        )
        cancelled = handle.stop
        summary = {
            "verdict": doc["summary"]["verdict"],
            "scenarios": doc["summary"]["scenarios"],
            "checks": doc["summary"]["checks"],
            "gates": [
                {"key": g["key"], "status": g["status"], "value": g.get("value")} for g in doc["gates"]
            ],
        }
        async with ctx.sessionmaker() as db, write_tx(db):
            row = await db.get(EvalRun, run_id)
            if row is not None:
                row.status = (
                    "cancelled" if cancelled else ("passed" if summary["verdict"] == "pass" else "failed")
                )
                row.finished_at = ctx.clock.now()
                row.suite_version = doc["suite"]["config_hash"]
                row.summary = summary
                row.report = doc
                row.config = {**(row.config or {}), "progress": {"results": list(handle.done)}}
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            await asyncio.shield(
                set_status(
                    "cancelled", finished_at=ctx.clock.now(), summary={"error": "cancelled at shutdown"}
                )
            )
        raise
    except Exception as exc:  # a run failure must never take the server down
        log.error("evaluation run failed: %s", type(exc).__name__, extra={"event": "eval_run_failed"})
        with contextlib.suppress(Exception):
            await set_status(
                "error",
                finished_at=ctx.clock.now(),
                summary={"error": f"{type(exc).__name__}: {str(exc)[:300]}"},
                config=None,
            )


@router.get("/runs", response_model=Page[RunSummary])
async def list_runs(
    request: Request, ctx: Ctx, db: DB, _: Principal, limit: LimitParam = 50, offset: OffsetParam = 0
) -> dict[str, Any]:
    """Runs, newest first (summary only; the report is in ``GET /runs/{id}``)."""
    reg = _registry(request)
    await _sweep_orphans(db, reg, ctx.clock.now())
    rows, total = await paginate(
        db, select(EvalRun).order_by(EvalRun.created_at.desc(), EvalRun.id.desc()), limit=limit, offset=offset
    )
    return {"items": [_summary(r, reg) for r in rows], "total": total, "limit": limit, "offset": offset}


@router.get("/runs/{run_id}", response_model=RunDetail)
async def get_run(run_id: str, request: Request, db: DB, _: Principal) -> dict[str, Any]:
    """One run with per-scenario, per-check results (``report.scenarios[].checks``) once finished."""
    row = await get_or_404(db, EvalRun, run_id, "evaluation run")
    out = _summary(row, _registry(request))
    out["gates"] = (row.report or {}).get("gates")
    out["report"] = row.report
    return out


@router.post("/runs/{run_id}/cancel", response_model=RunSummary)
async def cancel_run(run_id: str, request: Request, db: DB, _: Principal) -> dict[str, Any]:
    """Stop scheduling further scenarios; the scenario in progress finishes first."""
    row = await get_or_404(db, EvalRun, run_id, "evaluation run")
    reg = _registry(request)
    handle = reg.get(run_id)
    if row.status not in ACTIVE_STATES or handle is None:
        raise conflict("the run is not in progress")
    handle.stop = True
    return _summary(row, reg)


@router.get(
    "/runs/{run_id}/report",
    responses={200: {"content": {"application/json": {}, "text/markdown": {}, "text/html": {}}}},
    response_class=Response,
)
async def download_report(
    run_id: str,
    db: DB,
    _: Principal,
    format: Literal["json", "md", "html"] = Query("json"),
) -> Response:
    """Download the redacted report as JSON, Markdown or self-contained HTML (attachment)."""
    from keyladder.evals.report import render

    row = await get_or_404(db, EvalRun, run_id, "evaluation run")
    if row.report is None:
        raise conflict("the run has no report yet")
    media = {
        "json": "application/json",
        "md": "text/markdown; charset=utf-8",
        "html": "text/html; charset=utf-8",
    }
    return Response(
        render(row.report, format),
        media_type=media[format],
        headers={
            "content-disposition": f'attachment; filename="keyladder-eval-{run_id}.{format}"',
            "content-security-policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'",
            "x-content-type-options": "nosniff",
        },
    )


@router.get("/compare")
async def compare_runs(
    db: DB,
    _: Principal,
    a: str = Query(min_length=1, max_length=64),
    b: str = Query(min_length=1, max_length=64),
) -> dict[str, Any]:
    """Compare two finished runs: per-scenario verdict changes plus eligibility mistakes, fallback
    correctness, attempts, estimated (synthetic) cost and stub latency."""
    from keyladder.evals.compare import compare_reports

    ra = await get_or_404(db, EvalRun, a, "evaluation run")
    rb = await get_or_404(db, EvalRun, b, "evaluation run")
    if ra.report is None or rb.report is None:
        raise conflict("both runs must have finished with a report")
    la = (ra.config or {}).get("label") or a
    lb = (rb.config or {}).get("label") or b
    return compare_reports(ra.report, rb.report, label_a=la, label_b=lb)


@router.delete("/runs/{run_id}", response_model=Ok)
async def delete_run(run_id: str, request: Request, ctx: Ctx, db: DB, principal: Principal) -> Ok:
    """Delete a finished run and its stored report (audited)."""
    reg = _registry(request)
    async with write_tx(db):
        row = await get_or_404(db, EvalRun, run_id, "evaluation run")
        handle = reg.get(run_id)
        if (
            row.status in ACTIVE_STATES
            and handle is not None
            and handle.task is not None
            and not handle.task.done()
        ):
            raise conflict("cancel the run before deleting it")
        await db.delete(row)
        await record_audit(db, principal.actor, "eval.run.delete", "eval_run", run_id, clock=ctx.clock)
    reg.pop(run_id, None)
    return Ok()
