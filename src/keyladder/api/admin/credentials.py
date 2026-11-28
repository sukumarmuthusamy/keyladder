"""Provider credentials. Secrets are write-only: no response ever contains plaintext or ciphertext."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from keyladder.api.admin.common import (
    LimitParam,
    Name,
    OffsetParam,
    Ok,
    OutModel,
    Page,
    Slug,
    StrictModel,
    get_or_404,
    paginate,
)
from keyladder.api.deps import DB, Ctx, Principal
from keyladder.db.models import Credential, CredentialModel, ModelEntry, Project, QuotaPool
from keyladder.db.tx import write_tx
from keyladder.errors import ErrorCode, GatewayError, conflict, invalid
from keyladder.security.crypto import SecretDecryptError
from keyladder.security.redaction import redact_for_storage
from keyladder.services import credentials as creds
from keyladder.services.audit import changed_fields, record_audit
from keyladder.services.credentials import CredentialTestInput
from keyladder.services.env_import import note_credential_deleted
from keyladder.services.health_store import revalidate_credential
from keyladder.services.providers import custom_base_url_for, provider_exists

router = APIRouter(prefix="/credentials", tags=["credentials"])


class CredentialOut(OutModel):
    id: str
    provider_slug: str
    name: str
    priority: int
    enabled: bool
    pool_id: str | None
    allowed_project_ids: list[str] | None
    paid_allowed: bool
    billing: str = Field(
        default="unknown", description="free | paid | unknown (how the provider bills the key)"
    )
    max_concurrency: int | None
    cooldown_until: datetime | None
    health_state: str
    last_error_class: str | None
    last_validated_at: datetime | None
    last_validation_result: str | None
    last_validation_detail: str | None
    last_used_at: datetime | None
    expires_at: datetime | None
    rotation_note: str | None
    secret_version: int
    secret_fingerprint: str
    secret_hint: str = Field(description="last 4 characters (empty for short secrets)")
    secret_updated_at: datetime
    created_at: datetime
    updated_at: datetime


class _CredentialFields(StrictModel):
    priority: int | None = Field(default=None, ge=-1_000_000, le=1_000_000)
    enabled: bool | None = None
    pool_id: str | None = None
    allowed_project_ids: list[str] | None = Field(default=None, description="null = every project")
    paid_allowed: bool | None = None
    billing: Literal["free", "paid", "unknown"] | None = Field(
        default=None, description="'paid' makes even free-tier models paid on this key"
    )
    max_concurrency: int | None = Field(default=None, gt=0, le=100_000)
    expires_at: datetime | None = None
    rotation_note: str | None = Field(default=None, max_length=2000)


class CredentialCreate(_CredentialFields):
    provider_slug: Slug
    name: Name
    secret: SecretStr = Field(min_length=1, max_length=creds.MAX_SECRET_LENGTH)


class CredentialUpdate(_CredentialFields):
    name: Name | None = None


class SecretRotate(StrictModel):
    secret: SecretStr = Field(min_length=1, max_length=creds.MAX_SECRET_LENGTH)


class ReorderItem(StrictModel):
    id: str
    priority: int = Field(ge=-1_000_000, le=1_000_000)


class Reorder(StrictModel):
    items: list[ReorderItem] = Field(min_length=1, max_length=1000)


class BulkImport(StrictModel):
    text: SecretStr = Field(max_length=256 * 1024, description="lines of PROVIDER:NAME=secret")
    dry_run: bool = False


class BulkLineResult(BaseModel):
    line: int
    provider_slug: str | None
    name: str | None
    status: Literal["created", "would_create", "exists", "duplicate", "invalid"]
    error: str | None = None
    credential_id: str | None = None


class BulkResult(BaseModel):
    dry_run: bool
    results: list[BulkLineResult]
    created: int


class TestRequest(StrictModel):
    model_id: str | None = Field(default=None, description="models.id to probe (optional)")


class TestOut(BaseModel):
    status: str
    detail: str
    error_class: str | None
    latency_ms: int | None
    credential: CredentialOut


class AssignmentIn(StrictModel):
    model_id: str = Field(description="models.id")
    rank: int = Field(default=0, ge=0, le=100_000)
    enabled: bool = True


class Assignments(StrictModel):
    items: list[AssignmentIn] = Field(max_length=2000)


class AssignmentOut(BaseModel):
    model_id: str
    upstream_model_id: str
    rank: int
    enabled: bool


_META = (
    "name",
    "priority",
    "enabled",
    "pool_id",
    "allowed_project_ids",
    "paid_allowed",
    "billing",
    "max_concurrency",
    "expires_at",
    "rotation_note",
)
_NON_NULLABLE = frozenset({"name", "priority", "enabled", "paid_allowed", "billing"})


def _snapshot(row: Credential) -> dict[str, Any]:
    return {f: getattr(row, f) for f in _META}


async def _check_refs(db: AsyncSession, provider_slug: str, values: dict[str, Any]) -> None:
    pool_id = values.get("pool_id")
    if pool_id is not None:
        pool = await db.get(QuotaPool, pool_id)
        if pool is None:
            raise invalid("unknown pool", param="pool_id")
        if pool.provider_slug != provider_slug:
            raise invalid("pool belongs to another provider", param="pool_id")
    projects = values.get("allowed_project_ids")
    if projects:
        found = set((await db.execute(select(Project.id).where(Project.id.in_(projects)))).scalars())
        missing = sorted(set(projects) - found)
        if missing:
            raise invalid(f"unknown project(s): {', '.join(missing)}", param="allowed_project_ids")
        values["allowed_project_ids"] = sorted(set(projects))


@router.get("", response_model=Page[CredentialOut])
async def list_credentials(
    db: DB,
    _: Principal,
    limit: LimitParam = 100,
    offset: OffsetParam = 0,
    provider: str | None = Query(None),
    enabled: bool | None = Query(None),
    pool_id: str | None = Query(None),
) -> Page[CredentialOut]:
    stmt = select(Credential).order_by(Credential.provider_slug, Credential.priority, Credential.id)
    if provider is not None:
        stmt = stmt.where(Credential.provider_slug == provider)
    if enabled is not None:
        stmt = stmt.where(Credential.enabled == enabled)
    if pool_id is not None:
        stmt = stmt.where(Credential.pool_id == pool_id)
    rows, total = await paginate(db, stmt, limit=limit, offset=offset)
    return Page(
        items=[CredentialOut.model_validate(r) for r in rows], total=total, limit=limit, offset=offset
    )


@router.post("", response_model=CredentialOut, status_code=201)
async def create_credential(body: CredentialCreate, ctx: Ctx, db: DB, owner: Principal) -> CredentialOut:
    async with write_tx(db):
        if not await provider_exists(db, body.provider_slug):
            raise invalid(f"unknown provider {body.provider_slug!r}", param="provider_slug")
        exists = await db.execute(
            select(Credential.id).where(
                Credential.provider_slug == body.provider_slug, Credential.name == body.name
            )
        )
        if exists.first():
            raise conflict(f"credential {body.provider_slug}/{body.name} already exists")
        values = body.model_dump(exclude={"provider_slug", "name", "secret"}, exclude_none=True)
        await _check_refs(db, body.provider_slug, values)
        try:
            row = creds.new_credential(
                ctx.master_key,
                provider_slug=body.provider_slug,
                name=body.name,
                secret=body.secret.get_secret_value(),
                clock=ctx.clock,
                attrs=values,
            )
        except creds.SecretFormatError as exc:
            raise invalid(str(exc), param="secret") from exc
        await creds.add_credential(db, row)
        await record_audit(
            db,
            owner.actor,
            "credential.create",
            "credential",
            row.id,
            clock=ctx.clock,
            details={
                "provider_slug": row.provider_slug,
                "name": row.name,
                "fingerprint": row.secret_fingerprint,
            },
        )
    return CredentialOut.model_validate(row)


@router.post("/reorder", response_model=list[CredentialOut])
async def reorder(body: Reorder, ctx: Ctx, db: DB, owner: Principal) -> list[CredentialOut]:
    """Set many priorities atomically (all or nothing)."""
    ids = [item.id for item in body.items]
    if len(set(ids)) != len(ids):
        raise invalid("duplicate credential ids", param="items")
    async with write_tx(db):
        rows = {
            r.id: r for r in (await db.execute(select(Credential).where(Credential.id.in_(ids)))).scalars()
        }
        missing = sorted(set(ids) - set(rows))
        if missing:
            raise invalid(f"unknown credential(s): {', '.join(missing)}", param="items")
        changes = {}
        for item in body.items:
            row = rows[item.id]
            if row.priority != item.priority:
                changes[row.id] = {"from": row.priority, "to": item.priority}
                row.priority = item.priority
                row.updated_at = ctx.clock.now()
        if changes:
            await record_audit(
                db,
                owner.actor,
                "credential.reorder",
                "credential",
                None,
                clock=ctx.clock,
                details={"changes": changes},
            )
    ordered = sorted(rows.values(), key=lambda r: (r.provider_slug, r.priority, r.id))
    return [CredentialOut.model_validate(r) for r in ordered]


@router.post("/import", response_model=BulkResult)
async def bulk_import(body: BulkImport, ctx: Ctx, db: DB, owner: Principal) -> BulkResult:
    """Create credentials from pasted ``PROVIDER:NAME=secret`` lines. Existing provider/name pairs are left
    untouched (use PUT /credentials/{id}/secret to rotate). Secrets are never echoed back."""
    lines = creds.parse_bulk_text(body.text.get_secret_value())
    if len(lines) > 500:
        raise invalid("at most 500 credentials per import", param="text")
    results: list[BulkLineResult] = []
    created = 0
    async with write_tx(db):
        seen: set[tuple[str, str]] = set()
        for line in lines:
            base = {"line": line.line_no, "provider_slug": line.provider_slug, "name": line.name}
            if line.error or line.secret is None or line.provider_slug is None or line.name is None:
                results.append(BulkLineResult(**base, status="invalid", error=line.error or "invalid line"))
                continue
            key = (line.provider_slug, line.name)
            if key in seen:
                results.append(
                    BulkLineResult(**base, status="duplicate", error="repeated earlier in the input")
                )
                continue
            seen.add(key)
            if not await provider_exists(db, line.provider_slug):
                results.append(BulkLineResult(**base, status="invalid", error="unknown provider"))
                continue
            existing = (
                await db.execute(
                    select(Credential.id).where(Credential.provider_slug == key[0], Credential.name == key[1])
                )
            ).scalar_one_or_none()
            if existing is not None:
                results.append(BulkLineResult(**base, status="exists", credential_id=existing))
                continue
            if body.dry_run:
                results.append(BulkLineResult(**base, status="would_create"))
                continue
            row = creds.new_credential(
                ctx.master_key, provider_slug=key[0], name=key[1], secret=line.secret, clock=ctx.clock
            )
            await creds.add_credential(db, row)
            created += 1
            results.append(BulkLineResult(**base, status="created", credential_id=row.id))
        if created:
            await record_audit(
                db,
                owner.actor,
                "credential.bulk_import",
                "credential",
                None,
                clock=ctx.clock,
                details={"created": [r.credential_id for r in results if r.status == "created"]},
            )
    return BulkResult(dry_run=body.dry_run, results=results, created=created)


@router.get("/{credential_id}", response_model=CredentialOut)
async def get_credential(credential_id: str, db: DB, _: Principal) -> CredentialOut:
    return CredentialOut.model_validate(await get_or_404(db, Credential, credential_id, "credential"))


@router.patch("/{credential_id}", response_model=CredentialOut)
async def update_credential(
    credential_id: str, body: CredentialUpdate, ctx: Ctx, db: DB, owner: Principal
) -> CredentialOut:
    async with write_tx(db):
        row = await get_or_404(db, Credential, credential_id, "credential")
        values = {
            k: v
            for k, v in body.model_dump(exclude_unset=True).items()
            if not (v is None and k in _NON_NULLABLE)
        }
        await _check_refs(db, row.provider_slug, values)
        if "name" in values and values["name"] != row.name:
            clash = await db.execute(
                select(Credential.id).where(
                    Credential.provider_slug == row.provider_slug, Credential.name == values["name"]
                )
            )
            if clash.first():
                raise conflict("another credential of this provider has that name")
        before = _snapshot(row)
        for key, value in values.items():
            setattr(row, key, value)
        changes = changed_fields(before, _snapshot(row))
        if changes:
            row.updated_at = ctx.clock.now()
            await record_audit(
                db,
                owner.actor,
                "credential.update",
                "credential",
                row.id,
                clock=ctx.clock,
                details={"changes": changes},
            )
    return CredentialOut.model_validate(row)


async def _set_enabled(
    credential_id: str, enabled: bool, ctx: Ctx, db: DB, owner: Principal
) -> CredentialOut:
    async with write_tx(db):
        row = await get_or_404(db, Credential, credential_id, "credential")
        if row.enabled != enabled:
            row.enabled = enabled
            row.updated_at = ctx.clock.now()
            action = "credential.enable" if enabled else "credential.disable"
            await record_audit(db, owner.actor, action, "credential", row.id, clock=ctx.clock)
    return CredentialOut.model_validate(row)


@router.post("/{credential_id}/enable", response_model=CredentialOut)
async def enable_credential(credential_id: str, ctx: Ctx, db: DB, owner: Principal) -> CredentialOut:
    return await _set_enabled(credential_id, True, ctx, db, owner)


@router.post("/{credential_id}/disable", response_model=CredentialOut)
async def disable_credential(credential_id: str, ctx: Ctx, db: DB, owner: Principal) -> CredentialOut:
    return await _set_enabled(credential_id, False, ctx, db, owner)


@router.put("/{credential_id}/secret", response_model=CredentialOut)
async def rotate_secret(
    credential_id: str, body: SecretRotate, ctx: Ctx, db: DB, owner: Principal
) -> CredentialOut:
    """Replace the secret (new data key, version + 1); validation and health state are reset."""
    async with write_tx(db):
        row = await get_or_404(db, Credential, credential_id, "credential")
        old_fp = row.secret_fingerprint
        try:
            creds.replace_secret(ctx.master_key, row, body.secret.get_secret_value(), clock=ctx.clock)
        except creds.SecretFormatError as exc:
            raise invalid(str(exc), param="secret") from exc
        await record_audit(
            db,
            owner.actor,
            "credential.rotate_secret",
            "credential",
            row.id,
            clock=ctx.clock,
            details={
                "secret_version": row.secret_version,
                "old_fingerprint": old_fp,
                "new_fingerprint": row.secret_fingerprint,
            },
        )
    return CredentialOut.model_validate(row)


@router.delete("/{credential_id}", response_model=Ok)
async def delete_credential(credential_id: str, ctx: Ctx, db: DB, owner: Principal) -> Ok:
    async with write_tx(db):
        row = await get_or_404(db, Credential, credential_id, "credential")
        from_env = await note_credential_deleted(db, row, clock=ctx.clock)
        await db.delete(row)
        await record_audit(
            db,
            owner.actor,
            "credential.delete",
            "credential",
            credential_id,
            clock=ctx.clock,
            details={"provider_slug": row.provider_slug, "name": row.name, "env_sourced": from_env},
        )
    return Ok()


@router.post("/{credential_id}/test", response_model=TestOut)
async def test_credential(
    credential_id: str, body: TestRequest, ctx: Ctx, db: DB, owner: Principal
) -> TestOut:
    """Validate the credential with the configured CredentialTester and record the result."""
    row = await get_or_404(db, Credential, credential_id, "credential")
    model_upstream: str | None = None
    if body.model_id is not None:
        model = await get_or_404(db, ModelEntry, body.model_id, "model")
        if model.provider_slug != row.provider_slug:
            raise invalid("model belongs to another provider", param="model_id")
        model_upstream = model.model_id
    base_url = await custom_base_url_for(db, row.provider_slug)
    try:
        secret = creds.decrypt_credential_secret(ctx.master_key, row)
    except SecretDecryptError as exc:
        raise GatewayError(
            ErrorCode.secret_decrypt_failed, "stored secret could not be decrypted", 500
        ) from exc
    request = CredentialTestInput(
        credential_id=row.id,
        provider_slug=row.provider_slug,
        secret=secret,
        base_url=base_url,
        model_id=model_upstream,
    )
    await db.rollback()
    result = await ctx.credential_tester.test(request)
    detail = redact_for_storage(result.detail, extra_secrets=[secret]) or ""
    del secret, request
    async with write_tx(db):
        row = await get_or_404(db, Credential, credential_id, "credential")
        if result.status != "not_available":
            row.last_validated_at = result.checked_at or ctx.clock.now()
            row.last_validation_result = result.status
            row.last_validation_detail = detail
            row.last_error_class = result.error_class
            if result.status == "ok":
                row.health_state = "healthy"
                # A successful re-validation clears quarantine and model_not_found disablement.
                await revalidate_credential(db, row.id)
            elif result.error_class in ("auth_failed", "permission_denied"):
                row.health_state = "quarantined"
            else:
                row.health_state = "degraded"
        await record_audit(
            db,
            owner.actor,
            "credential.test",
            "credential",
            row.id,
            clock=ctx.clock,
            details={"status": result.status, "error_class": result.error_class},
        )
    return TestOut(
        status=result.status,
        detail=detail,
        error_class=result.error_class,
        latency_ms=result.latency_ms,
        credential=CredentialOut.model_validate(row),
    )


async def _assignments(db: AsyncSession, credential_id: str) -> list[AssignmentOut]:
    rows = (
        await db.execute(
            select(CredentialModel, ModelEntry.model_id)
            .join(ModelEntry, ModelEntry.id == CredentialModel.model_id)
            .where(CredentialModel.credential_id == credential_id)
            .order_by(CredentialModel.rank, ModelEntry.model_id)
        )
    ).all()
    return [
        AssignmentOut(model_id=a.model_id, upstream_model_id=upstream, rank=a.rank, enabled=a.enabled)
        for a, upstream in rows
    ]


@router.get("/{credential_id}/models", response_model=list[AssignmentOut], tags=["models"])
async def list_assignments(credential_id: str, db: DB, _: Principal) -> list[AssignmentOut]:
    await get_or_404(db, Credential, credential_id, "credential")
    return await _assignments(db, credential_id)


@router.put("/{credential_id}/models", response_model=list[AssignmentOut], tags=["models"])
async def set_assignments(
    credential_id: str, body: Assignments, ctx: Ctx, db: DB, owner: Principal
) -> list[AssignmentOut]:
    """Replace the credential's model list (order = rank ascending). Models must share its provider."""
    ids = [a.model_id for a in body.items]
    if len(set(ids)) != len(ids):
        raise invalid("duplicate model ids", param="items")
    async with write_tx(db):
        row = await get_or_404(db, Credential, credential_id, "credential")
        models = {
            m.id: m for m in (await db.execute(select(ModelEntry).where(ModelEntry.id.in_(ids)))).scalars()
        }
        missing = sorted(set(ids) - set(models))
        if missing:
            raise invalid(f"unknown model(s): {', '.join(missing)}", param="items")
        if any(m.provider_slug != row.provider_slug for m in models.values()):
            raise invalid("every model must belong to the credential's provider", param="items")
        existing = {
            a.model_id: a
            for a in (
                await db.execute(select(CredentialModel).where(CredentialModel.credential_id == row.id))
            ).scalars()
        }
        for model_id, assignment in existing.items():
            if model_id not in models:
                await db.delete(assignment)
        for item in body.items:
            current = existing.get(item.model_id)
            if current is None:
                db.add(
                    CredentialModel(
                        credential_id=row.id, model_id=item.model_id, rank=item.rank, enabled=item.enabled
                    )
                )
            else:
                current.rank, current.enabled = item.rank, item.enabled
        await db.flush()
        await record_audit(
            db,
            owner.actor,
            "credential.set_models",
            "credential",
            row.id,
            clock=ctx.clock,
            details={
                "models": [{"model_id": a.model_id, "rank": a.rank, "enabled": a.enabled} for a in body.items]
            },
        )
        return await _assignments(db, row.id)
