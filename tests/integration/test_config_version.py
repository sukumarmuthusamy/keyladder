"""The routing-config cache is never stale: every routing-relevant write bumps ``config_state.version``
(automatically, via session events), and the request path sees changes on the very next request — also
when the change is made by a *second process* (another app instance on the same database)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, select, update

from keyladder.db import config_version as cv
from keyladder.db.models import (
    AppSetting,
    Base,
    Credential,
    CredentialModel,
    DeploymentHealth,
    Limit,
    ModelEntry,
    Project,
    ProviderConfig,
    QuotaPool,
    Route,
    RouteVersion,
    VirtualKey,
)
from keyladder.db.tx import write_tx
from tests.integration.conftest import ladder_doc
from tests.integration.harness import CAPS_TEXT, Harness, harness, model_doc

HI = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}

#: model -> (attribute, new value) used to make a non-volatile change
CHANGES: dict[type[Any], tuple[str, Any]] = {
    ProviderConfig: ("display_name", "renamed"),
    QuotaPool: ("description", "changed"),
    Credential: ("priority", 42),
    ModelEntry: ("display_name", "changed"),
    CredentialModel: ("rank", 7),
    Route: ("description", "changed"),
    RouteVersion: ("comment", "changed"),
    Project: ("description", "changed"),
    VirtualKey: ("name", "changed"),
    Limit: ("description", "changed"),
    AppSetting: ("value", True),
}


def test_every_table_is_classified() -> None:
    tables = {t.name for t in Base.metadata.sorted_tables}
    assert not (cv.ROUTING_TABLES & cv.NON_ROUTING_TABLES)
    unclassified = tables - cv.ROUTING_TABLES - cv.NON_ROUTING_TABLES
    assert not unclassified, f"classify new tables in keyladder.db.config_version: {sorted(unclassified)}"
    assert {m.__tablename__ for m in CHANGES} == cv.ROUTING_TABLES


async def _seeded(h: Harness) -> None:
    await h.apply(
        {
            **ladder_doc(),
            "pools": [{"name": "pool", "provider": "gemini"}],
            "providers": [{"slug": "gemini", "display_name": "Gemini"}],
            "routes": [{"name": "r", "config": {"version": 1}}],
            "limits": [
                {"name": "l", "scope_type": "gateway", "metric": "requests", "window_kind": "day", "cap": 99}
            ],
        }
    )
    await h.create_key("app")


async def _version(h: Harness) -> int:
    async with h.maker() as db:
        return await cv.current_version(db)


async def test_every_routing_table_write_bumps_the_version(h: Harness) -> None:
    await _seeded(h)
    for model, (attr, value) in CHANGES.items():
        # ORM attribute change (flush path)
        before = await _version(h)
        async with h.maker() as db, write_tx(db):
            row = (await db.execute(select(model).limit(1))).scalar_one()
            if model is AppSetting:
                row.value = not bool(row.value) if isinstance(row.value, bool) else value
            else:
                setattr(row, attr, value)
        assert await _version(h) == before + 1, f"{model.__tablename__}: ORM update did not bump"
        # bulk ORM statement (do_orm_execute path)
        before = await _version(h)
        async with h.maker() as db, write_tx(db):
            column = getattr(model, attr)
            await db.execute(update(model).values({column: column}))
        assert await _version(h) == before + 1, f"{model.__tablename__}: bulk update did not bump"
    # deletes and inserts bump too
    before = await _version(h)
    async with h.maker() as db, write_tx(db):
        await db.execute(delete(Limit))
    assert await _version(h) == before + 1
    before = await _version(h)
    await h.apply({"models": [model_doc("groq", "brand-new", CAPS_TEXT)]})
    assert await _version(h) > before


async def test_volatile_and_non_routing_writes_do_not_bump(h: Harness) -> None:
    await _seeded(h)
    token, _ = await h.create_key("app", name="vol")
    assert (await h.chat(token, HI)).status_code == 200  # first use after the change rebuilds
    before = await _version(h)
    async with h.maker() as db, write_tx(db):
        cred = (await db.execute(select(Credential).limit(1))).scalar_one()
        cred.last_used_at = h.clock.now()
        key = (await db.execute(select(VirtualKey).limit(1))).scalar_one()
        key.last_used_at = h.clock.now()
    # a successful request writes ledger, health, traces and touches last_used_at: no bump
    for _ in range(3):
        h.clock.advance(timedelta(seconds=61))  # let the throttled touches fire
        assert (await h.chat(token, HI)).status_code == 200
    assert await _version(h) == before


async def test_cache_is_used_between_changes(ladder: Harness) -> None:
    h = ladder
    cache = h.app.state.gateway.snapshots
    for _ in range(3):
        assert (await h.chat(h.keys["app"], HI)).status_code == 200
    rebuilds = cache.rebuilds
    for _ in range(5):
        assert (await h.chat(h.keys["app"], HI)).status_code == 200
    assert cache.rebuilds == rebuilds  # warm requests never rebuild the configuration
    await h.set_credential("gemini", "Gemini-Primary", priority=99)
    assert (await h.chat(h.keys["app"], HI)).headers["x-keyladder-credential"] == "Gemini-Secondary"
    assert cache.rebuilds == rebuilds + 1


@asynccontextmanager
async def _second_process(h: Harness, data_dir: Path) -> AsyncIterator[Harness]:
    """Another app instance (its own engine, cache and runtime) on the same database and master key."""
    async with harness(data_dir, database_url=h.settings.resolved_database_url) as other:
        yield other


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)])
async def pair(
    request: pytest.FixtureRequest, data_dir: Path, setup_capture: Any
) -> AsyncIterator[tuple[Harness, Harness]]:
    url = None
    if request.param == "postgres":
        import os

        if not os.environ.get("KEYLADDER_TEST_PG_URL"):
            pytest.skip("set KEYLADDER_TEST_PG_URL to run PostgreSQL tests")
        from sqlalchemy import text

        from keyladder.db.engine import create_engine

        url = os.environ["KEYLADDER_TEST_PG_URL"]
        engine = create_engine(url)
        async with engine.begin() as conn:
            await conn.execute(text("DROP SCHEMA public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
        await engine.dispose()
    async with harness(data_dir, database_url=url) as a:
        await a.apply(ladder_doc())
        token, kid = await a.create_key("app")
        a.keys["app"], a.keys["app_id"] = token, kid
        async with _second_process(a, data_dir) as b:
            b.keys.update(a.keys)
            b.clock.set(a.clock.now())
            yield a, b


async def _served(h: Harness, token: str, body: dict[str, Any] | None = None) -> Any:
    return await h.chat(token, body or HI)


async def test_changes_from_another_process_apply_on_the_next_request(pair: tuple[Harness, Harness]) -> None:
    a, b = pair
    token = a.keys["app"]
    # warm both caches
    assert (await _served(a, token)).headers["x-keyladder-credential"] == "Gemini-Primary"
    assert (await _served(b, token)).headers["x-keyladder-credential"] == "Gemini-Primary"
    # config change in process A -> process B's very next request
    await a.set_credential("gemini", "Gemini-Primary", enabled=False)
    assert (await _served(b, token)).headers["x-keyladder-credential"] == "Gemini-Secondary"
    await a.set_credential("gemini", "Gemini-Primary", enabled=True)
    assert (await _served(b, token)).headers["x-keyladder-credential"] == "Gemini-Primary"
    # kill switch set by A
    await a.set_settings(kill_switch=True)
    assert (await _served(b, token)).status_code == 503
    await a.set_settings(kill_switch=False)
    assert (await _served(b, token)).status_code == 200
    # key revocation by A (auth is read fresh on every request)
    async with a.maker() as db, write_tx(db):
        await db.execute(
            update(VirtualKey).where(VirtualKey.id == a.keys["app_id"]).values(revoked_at=a.clock.now())
        )
    assert (await _served(b, token)).status_code == 401


async def test_project_disable_and_key_expiry_from_another_process(pair: tuple[Harness, Harness]) -> None:
    a, b = pair
    token = a.keys["app"]
    assert (await _served(b, token)).status_code == 200
    async with a.maker() as db, write_tx(db):
        await db.execute(update(Project).where(Project.slug == "app").values(enabled=False))
    assert (await _served(b, token)).status_code == 401
    async with a.maker() as db, write_tx(db):
        await db.execute(update(Project).where(Project.slug == "app").values(enabled=True))
    expiring, _ = await a.create_key("app", name="exp", expires_at=a.clock.now() + timedelta(minutes=1))
    assert (await _served(b, expiring)).status_code == 200
    b.clock.advance(timedelta(minutes=2))
    assert (await _served(b, expiring)).status_code == 401


async def test_paid_switch_from_another_process(pair: tuple[Harness, Harness]) -> None:
    a, b = pair
    token = a.keys["app"]
    await a.apply(
        {
            "models": [model_doc("openai", "mock-text", CAPS_TEXT, free=False, pricing=(150_000, 600_000))],
            "credentials": [
                {
                    "provider": "openai",
                    "name": "OpenAI-paid",
                    "secret": "${SECRET_OPENAI}",
                    "paid_allowed": True,
                    "models": [{"model": "mock-text", "rank": 0}],
                }
            ],
        }
    )
    pin = {**HI, "model": "openai/mock-text"}
    assert (await _served(b, token, pin)).status_code == 400  # paid disabled
    await a.set_settings(paid_usage_enabled=True)
    assert (await _served(b, token, pin)).status_code == 200
    await a.set_settings(paid_usage_enabled=False)
    assert (await _served(b, token, pin)).status_code == 400


async def test_limits_and_health_from_another_process_are_never_stale(pair: tuple[Harness, Harness]) -> None:
    a, b = pair
    token = a.keys["app"]
    assert (await _served(b, token)).status_code == 200
    # a limit created by A applies to B's next request (admission is transactional, never cached)
    await a.apply(
        {
            "limits": [
                {
                    "name": "one",
                    "scope_type": "project",
                    "scope": "app",
                    "metric": "requests",
                    "window_kind": "day",
                    "cap": 2,
                }
            ]
        }
    )
    assert (await _served(a, token)).status_code == 200  # 2/2 used (one before the limit existed)
    assert (await _served(b, token)).status_code == 429
    async with a.maker() as db, write_tx(db):
        await db.execute(delete(Limit))
    # deployment health written by A (cooldown after a 429) steers B's next request
    a.queue("gemini", "mock-text", {"behavior": "mock-429"})
    assert (await _served(a, token)).headers["x-keyladder-credential"] == "Gemini-Secondary"
    b.reset_upstreams()
    assert (await _served(b, token)).headers["x-keyladder-credential"] == "Gemini-Secondary"
    assert len(b.upstream_requests("gemini")) == 1  # B skipped A's cooling primary without calling it
    # circuit opened by A
    async with a.maker() as db, write_tx(db):
        primary = await a.credential_id("gemini", "Gemini-Secondary")
        await db.execute(
            update(DeploymentHealth)
            .where(DeploymentHealth.credential_id == primary)
            .values(state="open", opened_until=a.clock.now() + timedelta(minutes=5))
        )
    assert (await _served(b, token)).headers["x-keyladder-credential"] == "NVIDIA"
    # quarantine by A (credential health_state is routing-relevant: it bumps the version)
    await a.set_credential("nvidia", "NVIDIA", health_state="quarantined")
    assert (await _served(b, token)).headers["x-keyladder-credential"] == "OpenRouter"


async def test_backup_restore_bumps_the_version_for_running_processes(
    pair: tuple[Harness, Harness], tmp_path: Path
) -> None:
    from keyladder.services.backup import create_backup, read_backup, restore_backup

    a, b = pair
    token = a.keys["app"]
    assert (await _served(b, token)).headers["x-keyladder-credential"] == "Gemini-Primary"
    archive = tmp_path / "backup.zip"
    await create_backup(a.ctx.engine, a.maker, archive, clock=a.clock, master=a.ctx.master_key)
    await a.set_credential("gemini", "Gemini-Primary", enabled=False)
    assert (await _served(b, token)).headers["x-keyladder-credential"] == "Gemini-Secondary"
    before = await _version(a)
    await restore_backup(
        a.ctx.engine, read_backup(archive, a.ctx.master_key), a.ctx.master_key, clock=a.clock, force=True
    )
    assert await _version(a) > before
    # the restored configuration (primary enabled) is visible to the other process immediately
    assert (await _served(b, token)).headers["x-keyladder-credential"] == "Gemini-Primary"
