"""Process runtime shared by the HTTP server and the CLI: engine, migrations, master key."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from keyladder.clock import Clock, SystemClock
from keyladder.db import migrate
from keyladder.db.engine import create_engine, create_sessionmaker
from keyladder.db.tx import write_tx
from keyladder.security.crypto import IdentifierHasher, MasterKey
from keyladder.security.fs import ensure_private_dir
from keyladder.security.master_key import LoadedMasterKey, load_and_verify_master_key
from keyladder.services import app_settings
from keyladder.settings import Settings

log = logging.getLogger("keyladder.runtime")


class SchemaOutOfDateError(RuntimeError):
    pass


@dataclass
class Runtime:
    settings: Settings
    clock: Clock
    engine: AsyncEngine
    sessionmaker: async_sessionmaker[AsyncSession]
    loaded_key: LoadedMasterKey
    hasher: IdentifierHasher

    @property
    def master_key(self) -> MasterKey:
        return self.loaded_key.key

    async def close(self) -> None:
        await self.engine.dispose()


async def prepare_database(engine: AsyncEngine, *, auto_migrate: bool) -> None:
    if auto_migrate:
        await migrate.upgrade(engine)
        log.info("database schema at revision %s", migrate.head_revision(), extra={"event": "migrated"})
        return
    if not await migrate.is_up_to_date(engine):
        raise SchemaOutOfDateError(
            "database schema is not at the latest revision and KEYLADDER_AUTO_MIGRATE is false; "
            "run `keyladder migrate`"
        )


async def open_runtime(
    settings: Settings, clock: Clock | None = None, *, migrate_db: bool | None = None
) -> Runtime:
    from keyladder.providers.http import apply_upstream_settings

    apply_upstream_settings(settings)
    clock = clock or SystemClock()
    ensure_private_dir(settings.data_dir)
    engine = create_engine(settings.resolved_database_url)
    try:
        await prepare_database(
            engine, auto_migrate=settings.auto_migrate if migrate_db is None else migrate_db
        )
        maker = create_sessionmaker(engine)
        loaded = await load_and_verify_master_key(settings, maker, clock)
        async with maker() as session, write_tx(session):
            await app_settings.seed_defaults(session, clock=clock)
    except BaseException:
        await engine.dispose()
        raise
    return Runtime(settings, clock, engine, maker, loaded, IdentifierHasher.from_master(loaded.key))


@asynccontextmanager
async def runtime_scope(settings: Settings, clock: Clock | None = None) -> AsyncIterator[Runtime]:
    runtime = await open_runtime(settings, clock)
    try:
        yield runtime
    finally:
        await runtime.close()
