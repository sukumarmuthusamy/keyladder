"""Config export/import (non-secret YAML) and backup download."""

from __future__ import annotations

import tempfile
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from keyladder.api.admin.common import StrictModel
from keyladder.api.deps import DB, Ctx, Principal
from keyladder.db.tx import write_tx
from keyladder.errors import invalid
from keyladder.services.audit import record_audit
from keyladder.services.backup import create_backup, default_backup_name
from keyladder.services.config_io import (
    ApplyResult,
    apply_document,
    export_document,
    parse_document,
    render_yaml,
)

router = APIRouter(tags=["config"])


class ImportRequest(StrictModel):
    yaml: str = Field(max_length=2 * 1024 * 1024)
    prune: bool = False
    dry_run: bool = True
    confirm_paid_usage: bool = Field(
        default=False, description="must be true for a document that turns paid usage on"
    )


class ChangeOut(BaseModel):
    kind: str
    name: str
    action: str
    fields: list[str]
    effective_base_url: str | None = Field(
        default=None, description="for providers: the URL requests will go to after this change"
    )


class ImportResult(BaseModel):
    dry_run: bool
    changed: bool
    changes: list[ChangeOut]
    warnings: list[str] = []


class _DryRun(Exception):
    def __init__(self, result: ApplyResult) -> None:
        self.result = result


@router.get("/config/export", response_class=PlainTextResponse)
async def export_config(ctx: Ctx, db: DB, owner: Principal) -> PlainTextResponse:
    """Non-secret configuration as YAML (``keyladder apply`` format)."""
    doc = await export_document(db)
    await db.rollback()
    async with write_tx(db):
        await record_audit(db, owner.actor, "config.export", "config", None, clock=ctx.clock)
    return PlainTextResponse(render_yaml(doc), media_type="application/yaml")


@router.post("/config/import", response_model=ImportResult)
async def import_config(body: ImportRequest, ctx: Ctx, db: DB, owner: Principal) -> ImportResult:
    """Apply a configuration document (``dry_run`` defaults to true). Secret references are rejected here:
    credentials with secrets must be applied with ``keyladder apply`` on the server host."""
    doc = parse_document(body.yaml)
    if any(c.secret for c in doc.credentials):
        raise invalid(
            "secret references are only resolved by `keyladder apply` on the server host", param="yaml"
        )
    try:
        async with write_tx(db):
            result = await apply_document(
                db,
                doc,
                master=ctx.master_key,
                clock=ctx.clock,
                actor=owner.actor,
                prune=body.prune,
                confirm_paid_usage=body.confirm_paid_usage,
            )
            if body.dry_run:
                raise _DryRun(result)
    except _DryRun as dry:
        result = dry.result
    return ImportResult(
        dry_run=body.dry_run,
        changed=result.changed,
        changes=[
            ChangeOut(
                kind=c.kind,
                name=c.name,
                action=c.action,
                fields=list(c.fields),
                effective_base_url=c.effective_base_url,
            )
            for c in result.changes
        ],
        warnings=result.warnings,
    )


@router.post("/backup", tags=["backup"], response_class=FileResponse)
async def download_backup(ctx: Ctx, db: DB, owner: Principal) -> FileResponse:
    """Consistent backup archive (secrets stay encrypted; the master key is not included)."""
    # The file is the encrypted ``.klbak`` envelope; restoring it needs the same master key.
    tmpdir = Path(tempfile.mkdtemp(prefix="keyladder-backup-"))
    stamp = ctx.clock.now().strftime("%Y%m%dT%H%M%SZ")
    path = tmpdir / default_backup_name(stamp)
    info = await create_backup(ctx.engine, ctx.sessionmaker, path, clock=ctx.clock, master=ctx.master_key)
    async with write_tx(db):
        await record_audit(
            db,
            owner.actor,
            "backup.create",
            "backup",
            path.name,
            clock=ctx.clock,
            details={"schema_revision": info.schema_revision, "rows": info.row_counts},
        )

    def _cleanup() -> None:
        path.unlink(missing_ok=True)
        tmpdir.rmdir()

    return FileResponse(
        path, media_type="application/octet-stream", filename=path.name, background=BackgroundTask(_cleanup)
    )
