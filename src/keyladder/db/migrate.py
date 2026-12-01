"""Programmatic Alembic migrations (``upgrade head`` on startup and ``keyladder migrate``)."""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def alembic_config(extra_version_locations: Sequence[Path] = ()) -> Config:
    """``extra_version_locations``: additional revision directories. Only the evaluation lab uses it, to
    inject a deliberately failing revision (scenario ``operations.failed-migration``)."""
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("path_separator", "os")
    locations = [MIGRATIONS_DIR / "versions", *extra_version_locations]
    cfg.set_main_option("version_locations", os.pathsep.join(str(p) for p in locations))
    return cfg


def head_revision() -> str:
    script = ScriptDirectory.from_config(alembic_config())
    head = script.get_current_head()
    if head is None:
        raise RuntimeError("no migrations found")
    return head


def upgrade_on_connection(connection: Connection, revision: str) -> None:
    """Upgrade using an existing (sync) connection inside the caller's transaction."""
    _upgrade(connection, revision)


def _upgrade(connection: Connection, revision: str, extra: Sequence[Path] = ()) -> None:
    cfg = alembic_config(extra)
    cfg.attributes["connection"] = connection
    before = _current(connection)
    command.upgrade(cfg, revision)
    # A migration may rewrite routing data: make every process rebuild its cached routing config
    # (only when a revision was actually applied; a no-op upgrade writes nothing).
    from sqlalchemy import inspect, text

    if _current(connection) != before and "config_state" in inspect(connection).get_table_names():
        connection.execute(text("UPDATE config_state SET version = version + 1 WHERE id = 1"))


def _current(connection: Connection) -> str | None:
    return MigrationContext.configure(connection).get_current_revision()


async def upgrade(
    engine: AsyncEngine, revision: str = "head", *, extra_version_locations: Sequence[Path] = ()
) -> None:
    """Upgrade the database behind ``engine`` to ``revision`` (default: head) in one transaction: a
    failing revision rolls back everything this call changed, schema and data."""
    async with engine.begin() as conn:
        await conn.run_sync(_upgrade, revision, tuple(extra_version_locations))


async def current_revision(engine: AsyncEngine) -> str | None:
    async with engine.connect() as conn:
        return await conn.run_sync(_current)


async def is_up_to_date(engine: AsyncEngine) -> bool:
    return await current_revision(engine) == head_revision()
