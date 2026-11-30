"""Upstream model ids are normalised before they are compared with the registry (live-check) or stored
(discovery): Gemini lists ``models/gemini-2.5-flash`` for ``gemini-2.5-flash``. Fake adapters only."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

import pytest
from sqlalchemy import select

from keyladder.clock import FakeClock
from keyladder.db.models import ModelEntry
from keyladder.db.tx import write_tx
from keyladder.providers.base import CredentialCheck, ProviderProfile, UpstreamModelInfo
from keyladder.runtime import open_runtime
from keyladder.services.audit import CLI
from keyladder.services.catalog_sync import add_discovered_models, sync_catalog
from keyladder.services.live_check import CredentialReport, LiveCheckOptions, run_live_check
from keyladder.services.snapshot import ResolvedProvider
from keyladder.settings import Settings
from tests.helpers import add_credential


class FakeListingAdapter:
    """Answers the credential check and the model listing with raw, un-normalised upstream ids."""

    def __init__(self, profile: ProviderProfile, ids: Sequence[str]) -> None:
        self.profile = profile
        self.ids = list(ids)
        self.calls: list[str] = []

    async def check_credential(
        self, *, secret: Any, base_url: str, extra_headers: Mapping[str, str] | None = None
    ) -> CredentialCheck:
        self.calls.append("check")
        return CredentialCheck(ok=True, model_count=len(self.ids), http_status=200)

    async def list_models(
        self, *, secret: Any, base_url: str, extra_headers: Mapping[str, str] | None = None
    ) -> list[UpstreamModelInfo]:
        self.calls.append("list")
        return [UpstreamModelInfo(id=i) for i in self.ids]

    async def chat(self, req: Any) -> Any:  # pragma: no cover - never called in default mode
        raise AssertionError("no inference in default mode")


@pytest.fixture
async def rt(settings: Settings, clock: FakeClock) -> AsyncIterator[Any]:
    runtime = await open_runtime(settings, clock)
    async with runtime.sessionmaker() as db, write_tx(db):
        await sync_catalog(db, clock=clock)
    try:
        yield runtime
    finally:
        await runtime.close()


async def _check(rt: Any, clock: FakeClock, provider: str, ids: Sequence[str]) -> CredentialReport:
    await add_credential(
        rt.sessionmaker, rt.master_key, clock, provider=provider, name="main", secret="k-123456"
    )
    adapters: list[FakeListingAdapter] = []

    def factory(resolved: ResolvedProvider) -> Any:
        adapters.append(FakeListingAdapter(resolved.profile, ids))
        return adapters[-1]

    async def no(_: Any) -> bool:
        return False

    async def no_sleep(_: float) -> None:
        return None

    report = await run_live_check(
        rt.sessionmaker,
        rt.master_key,
        clock=clock,
        options=LiveCheckOptions(providers=(provider,), write=False),
        actor=CLI,
        adapter_for=factory,
        confirm=no,
        sleep=no_sleep,
    )
    assert adapters and adapters[0].calls == ["check", "list"]
    (cred,) = report.credentials
    assert cred.status == "ok", cred
    return cred


async def test_live_check_strips_gemini_models_prefix(rt: Any, clock: FakeClock) -> None:
    listed = [
        "models/gemini-2.5-flash",
        "models/gemini-2.5-flash-lite",
        "models/gemini-3.8-flash",
        "models/gemini-embedding-001",
        "models/gemini-2.5-flash-preview-tts",  # not in the registry
    ]
    cred = await _check(rt, clock, "gemini", listed)
    assert cred.models_listed == 5
    assert {"gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-3.8-flash"} <= set(cred.catalog_present)
    assert "gemini-2.5-flash" not in cred.catalog_missing
    assert "gemini-2.5-pro" in cred.catalog_missing  # really absent from this listing
    assert cred.unknown_upstream == 1


async def test_live_check_does_not_report_retired_models_as_missing(rt: Any, clock: FakeClock) -> None:
    async with rt.sessionmaker() as db, write_tx(db):
        row = (
            await db.execute(
                select(ModelEntry).where(
                    ModelEntry.provider_slug == "groq", ModelEntry.model_id == "openai/gpt-oss-20b"
                )
            )
        ).scalar_one()
        row.overrides = {**(row.overrides or {}), "lifecycle": "retired"}  # owner override counts too
    cred = await _check(rt, clock, "groq", ["openai/gpt-oss-120b", "whisper-large-v3"])
    assert cred.catalog_present == ["openai/gpt-oss-120b"]
    # llama-3.x are retired in the catalog, gpt-oss-20b by override: none of them is drift.
    assert cred.catalog_missing == ["qwen/qwen3.8-27b"]
    assert cred.unknown_upstream == 1


async def test_discovery_normalises_listing_ids(rt: Any, clock: FakeClock) -> None:
    listed = [UpstreamModelInfo(id="models/gemini-2.5-flash"), UpstreamModelInfo(id="models/gemini-new-x")]
    async with rt.sessionmaker() as db, write_tx(db):
        result = await add_discovered_models(db, provider_slug="gemini", listed=listed, clock=clock)
    assert result.existing == ["gemini-2.5-flash"] and result.added == ["gemini-new-x"]
    async with rt.sessionmaker() as db:
        ids = set(
            (
                await db.execute(select(ModelEntry.model_id).where(ModelEntry.provider_slug == "gemini"))
            ).scalars()
        )
    assert "gemini-new-x" in ids and not any(i.startswith("models/") for i in ids)
