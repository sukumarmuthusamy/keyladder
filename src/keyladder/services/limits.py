"""Limit validation shared by the admin API and ``keyladder apply``."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from keyladder.db.models import METRICS, SCOPE_TYPES, Credential, ModelEntry, Project, QuotaPool, VirtualKey
from keyladder.errors import invalid
from keyladder.quota.windows import WindowSpec, WindowSpecError, validate_window_spec
from keyladder.services.providers import provider_exists

MAX_CAP = 2**62


@dataclass(frozen=True)
class LimitShape:
    scope_type: str
    scope_id: str | None
    metric: str
    window_kind: str
    window_seconds: int | None
    timezone: str
    reset_offset_minutes: int
    cap: int
    reserve: int


def validate_limit_shape(shape: LimitShape) -> None:
    """Static checks (no database): enums, window/metric combination, cap/reserve bounds."""
    if shape.scope_type not in SCOPE_TYPES:
        raise invalid(f"scope_type must be one of {', '.join(SCOPE_TYPES)}", param="scope_type")
    if shape.metric not in METRICS:
        raise invalid(f"metric must be one of {', '.join(METRICS)}", param="metric")
    if shape.scope_type == "gateway" and shape.scope_id is not None:
        raise invalid("gateway limits have no scope_id", param="scope_id")
    if shape.scope_type != "gateway" and not shape.scope_id:
        raise invalid(f"{shape.scope_type} limits need a scope_id", param="scope_id")
    try:
        spec = WindowSpec.of(
            shape.window_kind, shape.window_seconds, shape.timezone, shape.reset_offset_minutes
        )
        validate_window_spec(spec)
    except WindowSpecError as exc:
        raise invalid(str(exc), param="window_kind") from exc
    if shape.metric == "concurrent" and shape.window_kind != "none":
        raise invalid("concurrent limits use window_kind 'none'", param="window_kind")
    if not 0 <= shape.cap <= MAX_CAP:
        raise invalid("cap must be between 0 and 2^62", param="cap")
    if not 0 <= shape.reserve <= shape.cap:
        raise invalid("reserve must be between 0 and cap", param="reserve")


async def scope_exists(db: AsyncSession, scope_type: str, scope_id: str | None) -> bool:
    if scope_type == "gateway":
        return scope_id is None
    if scope_id is None:
        return False
    if scope_type == "provider":
        return await provider_exists(db, scope_id)
    model = {
        "project": Project,
        "key": VirtualKey,
        "credential": Credential,
        "pool": QuotaPool,
        "model": ModelEntry,
    }[scope_type]
    return await db.get(model, scope_id) is not None


async def validate_limit(db: AsyncSession, shape: LimitShape) -> None:
    validate_limit_shape(shape)
    if not await scope_exists(db, shape.scope_type, shape.scope_id):
        raise invalid(f"{shape.scope_type} {shape.scope_id!r} does not exist", param="scope_id")
