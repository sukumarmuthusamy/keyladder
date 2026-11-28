"""Async engine and session factory.

SQLite specifics
----------------
* Every new DBAPI connection gets ``journal_mode=WAL``, ``foreign_keys=ON``, ``busy_timeout`` and
  ``synchronous=NORMAL``.
* The sqlite3 driver's legacy transaction control is disabled (``isolation_level = None``) and SQLAlchemy
  emits ``BEGIN`` itself from the ``begin`` engine event. That makes SELECTs transactional and lets
  :func:`keyladder.db.tx.write_tx` ask for ``BEGIN IMMEDIATE`` on a per-transaction basis by setting the
  ``keyladder_write_lock`` execution option before the connection begins.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from keyladder.db import config_version as _config_version  # noqa: F401 - registers the bump listeners
from keyladder.security import key_guard as _key_guard  # noqa: F401 - after the bump (lock order)
from keyladder.security.fs import ensure_private_dir, ensure_private_file

WRITE_LOCK_OPTION = "keyladder_write_lock"
SQLITE_BUSY_TIMEOUT_MS = 10_000


def is_sqlite_url(url: str) -> bool:
    return make_url(url).get_backend_name() == "sqlite"


def sqlite_file_path(url: str) -> Path | None:
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite":
        return None
    database = parsed.database
    if not database or database == ":memory:" or database.startswith("file:"):
        return None
    return Path(database)


def _install_sqlite_hooks(engine: AsyncEngine, busy_timeout_ms: int) -> None:
    sync_engine = engine.sync_engine

    @event.listens_for(sync_engine, "connect")
    def _on_connect(dbapi_connection: Any, _record: Any) -> None:
        # Take over transaction control from the sqlite3 driver (see module docstring).
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
            cursor.execute("PRAGMA foreign_keys = ON")
            cursor.execute("PRAGMA journal_mode = WAL")
            cursor.execute("PRAGMA synchronous = NORMAL")
        finally:
            cursor.close()

    @event.listens_for(sync_engine, "begin")
    def _on_begin(conn: Connection) -> None:
        if conn.get_execution_options().get(WRITE_LOCK_OPTION):
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            conn.exec_driver_sql("BEGIN")


def create_engine(
    url: str, *, echo: bool = False, busy_timeout_ms: int = SQLITE_BUSY_TIMEOUT_MS
) -> AsyncEngine:
    """Create the async engine for ``url`` with Keyladder's dialect setup applied."""
    # hide_parameters: SQL errors never carry bound values into logs or exceptions.
    kwargs: dict[str, Any] = {"echo": echo, "hide_parameters": True}
    sqlite = is_sqlite_url(url)
    if sqlite:
        path = sqlite_file_path(url)
        if path is not None:
            ensure_private_dir(path.parent, warn_if_open=False)
            ensure_private_file(path)
        # aiosqlite's own timeout is the busy timeout in seconds as well.
        kwargs["connect_args"] = {"timeout": busy_timeout_ms / 1000}
    else:
        kwargs["pool_pre_ping"] = True
    engine = create_async_engine(url, **kwargs)
    if sqlite:
        _install_sqlite_hooks(engine, busy_timeout_ms)
    return engine


def create_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, autoflush=True)


@asynccontextmanager
async def session_scope(maker: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    """A session that is always closed (and rolled back if still in a transaction)."""
    session = maker()
    try:
        yield session
    finally:
        await session.close()
