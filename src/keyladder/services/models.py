"""Model registry helpers: owner overrides layered over catalog data.

Catalog sync owns the descriptive columns of ``models`` (display_name, context_window, max_output_tokens,
capabilities, pricing, free_tier, lifecycle). Owner edits never overwrite those columns; they are stored in
``models.overrides`` keyed by field name and win when the effective view is computed. ``enabled`` and
``quality_tier`` are owner-only columns. For capabilities the override map is merged per capability.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from keyladder.clock import Clock
from keyladder.db.models import ModelEntry
from keyladder.services.audit import Actor, record_audit

OVERRIDABLE = (
    "display_name",
    "context_window",
    "max_output_tokens",
    "free_tier",
    "lifecycle",
    "pricing",
    "capabilities",
)
CAPABILITY_STATES = ("verified", "documented", "inferred", "unknown", "unsupported")


def effective_model(row: ModelEntry) -> dict[str, Any]:
    """The values routing should use for ``row`` (columns with owner overrides applied)."""
    overrides = row.overrides or {}
    capabilities = dict(row.capabilities or {})
    capabilities.update(overrides.get("capabilities") or {})
    view: dict[str, Any] = {
        "id": row.id,
        "provider_slug": row.provider_slug,
        "model_id": row.model_id,
        "enabled": row.enabled,
        "quality_tier": row.quality_tier,
        "origin": row.origin,
        "catalog_version": row.catalog_version,
        "display_name": row.display_name,
        "context_window": row.context_window,
        "max_output_tokens": row.max_output_tokens,
        "free_tier": row.free_tier,
        "lifecycle": row.lifecycle,
        "pricing": row.pricing,
    }
    for field in OVERRIDABLE:
        if field != "capabilities" and field in overrides:
            view[field] = overrides[field]
    view["capabilities"] = capabilities
    return view


PROBE_STATES = ("verified", "unsupported")


async def record_probe_result(
    db: AsyncSession,
    row: ModelEntry,
    capability: str,
    state: str,
    *,
    source: str,
    checked_at: datetime,
    actor: Actor,
    clock: Clock,
    details: dict[str, Any] | None = None,
) -> bool:
    """Record a probe-established capability state in the owner override layer (survives catalog sync, read
    by routing through :func:`effective_model`). Writes via the ORM so flush-time hooks (config version)
    see the change, and audits it. Returns True if the stored state changed."""
    if state not in PROBE_STATES:
        raise ValueError(f"probe results must be one of {PROBE_STATES}")
    overrides = dict(row.overrides or {})
    capabilities = dict(overrides.get("capabilities") or {})
    previous = capabilities.get(capability)
    entry = {"state": state, "source": source, "checked_at": checked_at.isoformat()}
    if isinstance(previous, dict) and previous.get("state") == state and previous.get("source") == source:
        changed = False
    else:
        changed = True
    capabilities[capability] = entry
    overrides["capabilities"] = capabilities
    row.overrides = overrides
    row.updated_at = clock.now()
    await db.flush()
    await record_audit(
        db,
        actor,
        "model.capability_probe",
        "model",
        row.id,
        clock=clock,
        details={"capability": capability, "state": state, "source": source, **(details or {})},
    )
    return changed
