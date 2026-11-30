"""Catalog → ``models`` table synchronisation, model discovery, and the credential → model mapping rule.

Catalog sync (run at startup)
-----------------------------
* Every model in the bundled catalog (``keyladder.catalog.registry.load_model_catalog``) is upserted with
  ``origin = catalog`` and the catalog version. Sync owns the *descriptive* columns only (display name,
  context window, max output, capabilities, pricing, free tier, lifecycle). It never touches ``enabled``,
  ``quality_tier`` (except when it creates the row) or ``overrides`` — owner edits always survive a sync.
* A row the owner created manually (``origin = manual``) with the same provider/model id is left alone.
  A previously *discovered* row is promoted to ``catalog`` (catalog data is better than "unknown").
* A ``catalog`` row whose model disappeared from the catalog is **not deleted** (history, credential
  assignments and owner overrides depend on it): its ``catalog_version`` becomes ``removed:<version>`` so the
  dashboard can flag it. Routing keeps using it unless the owner disables it.
* The catalog lifecycle vocabulary is wider than the table's CHECK constraint: ``preview`` and ``unknown``
  are stored as ``active`` (the catalog value is kept in ``capabilities`` metadata as ``_catalog_lifecycle``).

Credential → model mapping (used by the snapshot builder)
--------------------------------------------------------
* A credential **without** ``credential_models`` rows serves every enabled model of its provider, in
  catalog order (catalog models in the order of ``models.yaml``; discovered/manual models after them, by
  upstream model id).
* A credential **with** rows serves exactly the rows marked ``enabled``, ordered by ``rank`` then upstream
  model id. Explicit rows restrict and order; they never add models of another provider.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from keyladder.catalog.capabilities import CapabilityState
from keyladder.catalog.registry import CatalogModel, ModelCatalog, get_profile, load_model_catalog
from keyladder.clock import Clock
from keyladder.db.models import ModelEntry
from keyladder.ids import new_ulid
from keyladder.providers.base import ProfileQuirks, UpstreamModelInfo

_LIFECYCLE_MAP = {"active": "active", "deprecated": "deprecated", "retired": "retired"}
REMOVED_PREFIX = "removed:"
#: rank offset for models that are not in the catalog (discovered/manual) when no explicit rows exist.
NON_CATALOG_RANK = 100_000


def catalog_capabilities(model: CatalogModel, checked_date: str) -> dict[str, Any]:
    """Catalog states with their provenance. ``verified`` states come from a dated live probe
    (``live_probe`` in models.yaml) and say so; every other state carries the model's catalog source."""
    caps: dict[str, Any] = {}
    for cap, state in model.capabilities.items():
        if state is CapabilityState.VERIFIED and model.live_probe:
            caps[cap.value] = {
                "state": state.value,
                "source": "catalog:live_probe",
                "checked_at": model.live_probe,
            }
        else:
            caps[cap.value] = {
                "state": state.value,
                "source": f"catalog:{model.source}",
                "checked_at": checked_date,
            }
    return caps


def catalog_pricing(model: CatalogModel, checked_date: str) -> dict[str, Any] | None:
    if model.pricing is None:
        return None
    return {
        "input_micro_usd_per_mtok": model.pricing.input_micro_usd_per_mtok,
        "output_micro_usd_per_mtok": model.pricing.output_micro_usd_per_mtok,
        "source": f"catalog:{model.source}",
        "checked_at": checked_date,
    }


def _descriptive(model: CatalogModel, catalog: ModelCatalog) -> dict[str, Any]:
    return {
        "display_name": model.display_name,
        "context_window": model.context_window,
        "max_output_tokens": model.max_output_tokens,
        "capabilities": catalog_capabilities(model, catalog.checked_date),
        "pricing": catalog_pricing(model, catalog.checked_date),
        "free_tier": model.free_tier,
        "lifecycle": _LIFECYCLE_MAP.get(model.lifecycle.value, "active"),
    }


@dataclass
class SyncReport:
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    unchanged: int = 0
    removed: list[str] = field(default_factory=list)
    skipped_manual: list[str] = field(default_factory=list)
    catalog_version: str = ""


async def sync_catalog(db: AsyncSession, *, clock: Clock, catalog: ModelCatalog | None = None) -> SyncReport:
    """Upsert catalog models (call inside a write transaction)."""
    catalog = catalog or load_model_catalog()
    report = SyncReport(catalog_version=catalog.catalog_version)
    now = clock.now()
    rows = {(r.provider_slug, r.model_id): r for r in (await db.execute(select(ModelEntry))).scalars()}
    seen: set[tuple[str, str]] = set()
    for model in catalog.models:
        key = (model.provider_slug, model.model_id)
        seen.add(key)
        values = _descriptive(model, catalog)
        row = rows.get(key)
        name = f"{key[0]}/{key[1]}"
        if row is None:
            db.add(
                ModelEntry(
                    id=new_ulid(clock),
                    provider_slug=model.provider_slug,
                    model_id=model.model_id,
                    enabled=True,
                    quality_tier=model.quality_tier,
                    origin="catalog",
                    catalog_version=catalog.catalog_version,
                    overrides={},
                    created_at=now,
                    updated_at=now,
                    **values,
                )
            )
            report.created.append(name)
            continue
        if row.origin == "manual":
            report.skipped_manual.append(name)
            continue
        changed = False
        for column, value in values.items():
            if getattr(row, column) != value:
                setattr(row, column, value)
                changed = True
        if row.origin != "catalog":
            row.origin = "catalog"
            changed = True
        if row.catalog_version != catalog.catalog_version:
            row.catalog_version = catalog.catalog_version
            changed = True
        if changed:
            row.updated_at = now
            report.updated.append(name)
        else:
            report.unchanged += 1
    for key, row in rows.items():
        if row.origin == "catalog" and key not in seen:
            marker = f"{REMOVED_PREFIX}{catalog.catalog_version}"
            if not (row.catalog_version or "").startswith(REMOVED_PREFIX):
                row.catalog_version = marker
                row.updated_at = now
                report.removed.append(f"{key[0]}/{key[1]}")
    await db.flush()
    return report


def catalog_order(catalog: ModelCatalog | None = None) -> dict[tuple[str, str], int]:
    """``(provider, model_id) -> position`` in the bundled catalog (the default serving order)."""
    catalog = catalog or load_model_catalog()
    return {(m.provider_slug, m.model_id): i for i, m in enumerate(catalog.models)}


#: Discovery bounds (a hostile or broken listing must not flood the registry: every /v1 request loads it).
MAX_NEW_MODELS_PER_DISCOVERY = 2000
MAX_DISCOVERED_MODELS_PER_PROVIDER = 5000
MAX_DISCOVERED_CONTEXT_WINDOW = 10_000_000
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._:/@+-]{1,256}$")
MAX_REPORTED_SKIPS = 50


@dataclass(frozen=True)
class DiscoveryResult:
    added: list[str]
    existing: list[str]
    total: int
    skipped: list[dict[str, str]] = field(default_factory=list)
    skipped_count: int = 0
    truncated: bool = False


def _clean_context(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = int(value)
    except (OverflowError, ValueError):  # inf / nan
        return None
    if number <= 0:
        return None
    return min(number, MAX_DISCOVERED_CONTEXT_WINDOW)


def _clean_display(value: str | None) -> str | None:
    if not value:
        return None
    printable = "".join(ch for ch in value if ch.isprintable())
    return printable[:256] or None


async def add_discovered_models(
    db: AsyncSession, *, provider_slug: str, listed: Iterable[UpstreamModelInfo], clock: Clock
) -> DiscoveryResult:
    """Insert ``origin = discovered`` rows for listed models we do not know yet.

    Capabilities are unknown except ``chat: inferred`` (the provider's chat-completions endpoint lists the
    model). Pricing and free tier are unknown, so routing treats the model as paid with unknown price and
    never uses it until the owner fills those in. Context window is taken from the listing when present
    (provider-reported, clamped to ``MAX_DISCOVERED_CONTEXT_WINDOW``).

    Bounds: ids must match ``MODEL_ID_RE``; at most ``MAX_NEW_MODELS_PER_DISCOVERY`` new rows per call and
    ``MAX_DISCOVERED_MODELS_PER_PROVIDER`` discovered rows per provider in total (``truncated`` is set when a
    cap stops the insert). Invalid entries are skipped and reported, never an error.
    """
    now = clock.now()
    existing_ids = set(
        (
            await db.execute(select(ModelEntry.model_id).where(ModelEntry.provider_slug == provider_slug))
        ).scalars()
    )
    already_discovered = int(
        (
            await db.execute(
                select(func.count())
                .select_from(ModelEntry)
                .where(ModelEntry.provider_slug == provider_slug, ModelEntry.origin == "discovered")
            )
        ).scalar_one()
    )
    budget = max(
        0, min(MAX_NEW_MODELS_PER_DISCOVERY, MAX_DISCOVERED_MODELS_PER_PROVIDER - already_discovered)
    )
    added: list[str] = []
    existing: list[str] = []
    skipped: list[dict[str, str]] = []
    skipped_count = 0
    truncated = False
    seen: set[str] = set()

    def skip(model_id: object, reason: str) -> None:
        nonlocal skipped_count
        skipped_count += 1
        if len(skipped) < MAX_REPORTED_SKIPS:
            shown = model_id if isinstance(model_id, str) else repr(model_id)
            skipped.append({"id": "".join(ch for ch in shown[:64] if ch.isprintable()), "reason": reason})

    try:  # listing-id normalisation (e.g. Gemini's ``models/`` prefix); adapters already apply it
        quirks: ProfileQuirks | None = get_profile(provider_slug).quirks
    except KeyError:  # custom provider slug
        quirks = None
    for info in listed:
        mid = info.id
        if quirks is not None and isinstance(mid, str):
            mid = quirks.listed_model_id(mid)
        if not isinstance(mid, str) or not MODEL_ID_RE.fullmatch(mid):
            skip(mid, "invalid_model_id")
            continue
        if mid in seen:
            skip(mid, "duplicate")
            continue
        seen.add(mid)
        if mid in existing_ids:
            existing.append(mid)
            continue
        if len(added) >= budget:
            truncated = True
            skipped_count += 1
            continue
        db.add(
            ModelEntry(
                id=new_ulid(clock),
                provider_slug=provider_slug,
                model_id=mid,
                display_name=_clean_display(info.display_name),
                enabled=True,
                context_window=_clean_context(info.context_window),
                max_output_tokens=None,
                capabilities={
                    "chat": {
                        "state": CapabilityState.INFERRED.value,
                        "source": "discovered:provider_model_listing",
                        "checked_at": now.isoformat(),
                    }
                },
                pricing=None,
                free_tier=None,
                lifecycle="active",
                origin="discovered",
                catalog_version=None,
                overrides={},
                created_at=now,
                updated_at=now,
            )
        )
        added.append(mid)
    await db.flush()
    return DiscoveryResult(
        added=added,
        existing=existing,
        total=len(seen),
        skipped=skipped,
        skipped_count=skipped_count,
        truncated=truncated,
    )
