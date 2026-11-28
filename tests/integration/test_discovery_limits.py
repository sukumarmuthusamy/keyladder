"""N5 (review 3): model discovery is bounded (count, id charset/length, numeric fields); never a 500."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy import func, select

from keyladder.db.models import ModelEntry
from keyladder.services import catalog_sync
from tests.integration.harness import Harness


def _listing(n: int, *, start: int = 0, extra: list[dict[str, Any]] | None = None) -> Any:
    def handler(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith("/models"):
            data: list[dict[str, Any]] = [{"id": f"model-{i}"} for i in range(start, start + n)]
            data.extend(extra or [])
            return httpx.Response(200, json={"object": "list", "data": data})
        return None

    return handler


async def _discovered(h: Harness) -> list[ModelEntry]:
    async with h.maker() as db:
        return list(
            (
                await db.execute(
                    select(ModelEntry).where(
                        ModelEntry.provider_slug == "groq", ModelEntry.origin == "discovered"
                    )
                )
            ).scalars()
        )


async def test_discovery_is_capped_and_skips_invalid_entries(ladder: Harness) -> None:
    h = ladder
    admin = await h.admin()
    cid = await h.credential_id("groq", "Groq")
    hostile = [
        {"id": "m-<img src=x onerror=alert(1)>"},
        {"id": "x" * 300},
        {"id": ""},
        {"id": "huge-context", "context_length": 10**30},
        {"id": "negative-context", "context_length": -5},
    ]
    h.router.override = _listing(2500, extra=hostile)
    r = await admin.post(f"/admin/api/credentials/{cid}/discover-models")
    assert r.status_code == 200, r.text
    out = r.json()
    assert len(out["added"]) == catalog_sync.MAX_NEW_MODELS_PER_DISCOVERY == 2000
    assert out["truncated"] is True
    reasons = {s["reason"] for s in out["skipped"]}
    assert "invalid_model_id" in reasons and out["skipped_count"] >= 3
    stored = {m.model_id: m for m in await _discovered(h)}
    assert not any("<" in mid for mid in stored)
    assert all(len(mid) <= 256 for mid in stored)


async def test_discovery_clamps_numeric_fields(ladder: Harness) -> None:
    h = ladder
    admin = await h.admin()
    cid = await h.credential_id("groq", "Groq")
    h.router.override = _listing(
        0,
        extra=[
            {"id": "huge-context", "context_length": 10**30},
            {"id": "float-context", "context_length": 1e300},
            {"id": "negative-context", "context_length": -5},
        ],
    )
    r = await admin.post(f"/admin/api/credentials/{cid}/discover-models")
    assert r.status_code == 200, r.text
    stored = {m.model_id: m for m in await _discovered(h)}
    assert stored["huge-context"].context_window == catalog_sync.MAX_DISCOVERED_CONTEXT_WINDOW
    assert stored["float-context"].context_window == catalog_sync.MAX_DISCOVERED_CONTEXT_WINDOW
    assert stored["negative-context"].context_window is None


async def test_discovery_total_per_provider_is_capped(
    ladder: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = ladder
    monkeypatch.setattr(catalog_sync, "MAX_DISCOVERED_MODELS_PER_PROVIDER", 150)
    admin = await h.admin()
    cid = await h.credential_id("groq", "Groq")
    h.router.override = _listing(100)
    assert len((await admin.post(f"/admin/api/credentials/{cid}/discover-models")).json()["added"]) == 100
    h.router.override = _listing(100, start=100)
    out = (await admin.post(f"/admin/api/credentials/{cid}/discover-models")).json()
    assert len(out["added"]) == 50 and out["truncated"] is True
    async with h.maker() as db:
        n = (
            await db.execute(
                select(func.count())
                .select_from(ModelEntry)
                .where(ModelEntry.provider_slug == "groq", ModelEntry.origin == "discovered")
            )
        ).scalar_one()
    assert n == 150
