"""Background reconciliation of the usage ledger, plus trace/audit retention.

Every ``interval`` seconds (``app.state.reconcile_interval_s``, default 30):

* ``reserved`` rows whose lease expired and that were **never dispatched** (``dispatched_at IS NULL``) are
  ``released``: nothing reached the provider (e.g. the process crashed between admission and dispatch).
* ``reserved`` rows whose lease expired **after dispatch** become ``uncertain``: the provider may have
  processed (and billed) the attempt. Uncertain rows keep counting their reserved amounts toward every limit
  until the owner resolves them (``/admin/api/ledger/...``).
* Traces past ``retention_until`` and audit events older than ``audit_retention_days`` are deleted.
* Opt-in captured content (``trace_contents``) past its ``expires_at`` (``content_capture_retention_hours``,
  default 24 h) is deleted, whatever the trace's own retention.

The ledger itself (``usage_entries``) is never pruned: it is the usage history limits are computed from.
The lease-expiry writes live in ``keyladder.quota.admission.expire_leases`` (only ``quota/`` writes the
ledger).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

from sqlalchemy import delete
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from keyladder.clock import Clock
from keyladder.db.models import AuditEvent, RequestTrace
from keyladder.db.tx import write_tx
from keyladder.quota import admission
from keyladder.services import app_settings, content_capture

if TYPE_CHECKING:
    from fastapi import FastAPI

log = logging.getLogger("keyladder.reconciler")

DEFAULT_INTERVAL_S = 30.0


@dataclass(frozen=True)
class ReconcileReport:
    released: int
    uncertain: int
    traces_pruned: int
    audit_pruned: int
    content_purged: int = 0


def _count(result: object) -> int:
    return int(getattr(result, "rowcount", 0) or 0)


async def reconcile_once(maker: async_sessionmaker[AsyncSession], clock: Clock) -> ReconcileReport:
    now = clock.now()
    async with maker() as db, write_tx(db):
        released, uncertain = await admission.expire_leases(db, now)
    async with maker() as db:
        settings = await app_settings.get_all(db)
    audit_days = int(settings.get("audit_retention_days", 90))
    async with maker() as db, write_tx(db):
        traces = await db.execute(
            delete(RequestTrace).where(
                RequestTrace.retention_until.is_not(None), RequestTrace.retention_until < now
            )
        )
        audit = await db.execute(delete(AuditEvent).where(AuditEvent.ts < now - timedelta(days=audit_days)))
        content = await content_capture.purge_expired(db, now)
    report = ReconcileReport(released, uncertain, _count(traces), _count(audit), content)
    if report.released or report.uncertain:
        log.info(
            "reconciler: %d released, %d uncertain",
            report.released,
            report.uncertain,
            extra={"event": "ledger_reconciled", "count": report.released + report.uncertain},
        )
    return report


async def reconciler_task(app: FastAPI) -> None:
    """``app.state.background_tasks`` entry: run :func:`reconcile_once` forever."""
    interval = float(getattr(app.state, "reconcile_interval_s", DEFAULT_INTERVAL_S))
    while True:
        ctx = getattr(app.state, "ctx", None)
        if ctx is not None:
            try:
                await reconcile_once(ctx.sessionmaker, ctx.clock)
            except SQLAlchemyError as exc:
                log.warning("reconciler pass failed: %s", type(exc).__name__)
        await asyncio.sleep(interval)
